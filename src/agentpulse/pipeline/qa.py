from __future__ import annotations

import asyncio
import json
import math
import re
import threading
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agentpulse.core.config import Settings
from agentpulse.infra.embeddings import EmbeddingClient, EmbeddingError, cosine_similarity
from agentpulse.infra.llm import LLMClient

_ASCII = re.compile(r"[a-z0-9][a-z0-9.\-+#]*")
_CJK = re.compile(r"[\u4e00-\u9fff]+")
_SENTENCE = re.compile(r"[^。！？!?\n]+[。！？!?]?")

MAX_PASSAGES = 6
MAX_PASSAGE_CHARS = 700
MAX_ANSWER_CHARS = 1200
LLM_TIMEOUT = 60

# 中文提问、英文论文很常见；用小词表做跨语言查询扩展，避免中文问句只能命中中文主题句。
_QUERY_EXPANSIONS: dict[str, tuple[str, ...]] = {
    "方法": ("method", "approach"),
    "模型": ("model", "models"),
    "框架": ("framework", "architecture"),
    "实验": ("experiment", "results"),
    "评测": ("evaluation", "benchmark"),
    "基准": ("benchmark",),
    "数据集": ("dataset", "data"),
    "贡献": ("contribution",),
    "创新": ("novel",),
    "局限": ("limitation",),
    "问题": ("problem", "challenge"),
    "挑战": ("challenge",),
    "差异": ("difference", "compare"),
    "比较": ("compare", "comparison"),
    "趋势": ("trend",),
    "训练": ("training", "train"),
    "推理": ("reasoning", "inference"),
    "智能体": ("agent", "agents"),
    "多智能体": ("multi-agent", "multiagent"),
    "检索": ("retrieval", "retrieve"),
    "生成": ("generation", "generate"),
    "综述": ("survey", "review"),
    "性能": ("performance",),
    "应用": ("application",),
    "安全": ("safety",),
    "对齐": ("alignment",),
    "提示": ("prompt", "prompting"),
    "微调": ("fine-tuning", "tuning"),
    "任务": ("task", "tasks"),
}

_SYSTEM = """你是论文阅读助手。只能依据用户提供的资料回答问题，不要引入资料之外的事实。
如果资料不足以回答，直接说明缺少哪类信息，不要猜测。
只输出 JSON：{"answer": "中文回答，可用要点列表", "citations": ["uid"], "insufficient": false}
citations 只能使用资料中给出的 uid。"""

_EXPAND_SYSTEM = """把用户的问题转写成英文检索关键词，覆盖其中的技术概念与任务对象。
只输出 JSON：{"keywords": ["..."]}，4-8 个英文关键词或短语，不要解释。"""

# 提问里的泛化词不参与相关性判断，否则「论文 / 方法 / 差异」会命中所有片段
_GENERIC_TERMS = {
    "论文", "文章", "这些", "那些", "这个", "那个", "主要", "什么", "有啥",
    "哪些", "如何", "怎么", "怎样", "区别", "差异", "不同", "对比", "比较",
    "方法", "研究", "相关", "一个", "可以", "是否", "以及", "并且", "请问",
    "一下", "多少", "为什么", "还有", "分别",
}

# 问题意图 → 从逐篇精读结果里取哪些字段
_INTENT_FIELDS: dict[str, tuple[tuple[str, str], ...]] = {
    "method": (("method", "方法"),),
    "contribution": (("contribution", "贡献"),),
    "limitation": (("limitations", "局限"),),
    "evaluation": (("method", "方法"), ("contribution", "结论")),
    "general": (("contribution", "贡献"), ("method", "方法"), ("problem", "问题")),
}
_INTENT_WORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("method", ("方法", "技术路线", "做法", "实现方式", "怎么实现")),
    ("contribution", ("贡献", "创新", "亮点", "提出了什么")),
    ("limitation", ("局限", "不足", "缺点", "短板", "风险")),
    ("evaluation", ("实验", "评测", "数据集", "效果", "性能", "准确率")),
)


@dataclass
class Passage:
    """可检索的资料片段：一篇论文的摘要或精读结论，或一个主题归纳。"""

    key: str
    title: str
    kind: str
    text: str
    uids: list[str] = field(default_factory=list)
    terms: Counter = field(default_factory=Counter)


@dataclass
class RunCorpus:
    """一轮任务的可检索语料：片段、索引、BM25 统计量与（可选）向量。

    按 run 缓存，避免每次问答都重读 JSON、重新分词与重算文档频率。
    """

    passages: list[Passage]
    index: dict[str, dict]
    analyses: list[dict]
    doc_freq: Counter
    avg_len: float
    sig: tuple
    embed_model: str = ""
    embeddings: dict[str, list[float]] | None = None  # None=未加载；dict=已加载（含空）
    embed_error: str = ""


# run_dir(str) -> 语料缓存；按 run 加锁，避免并发请求重复构建/重复向量化
_CORPUS_CACHE: dict[str, RunCorpus] = {}
_CORPUS_LOCKS: dict[str, asyncio.Lock] = {}
_LOCKS_GUARD = __import__("threading").Lock()
# 向量化失败后的短暂冷却，避免每个问题都去打一次必失败的上游
_EMBED_COOLDOWN: dict[str, float] = {}
_EMBED_COOLDOWN_SECONDS = 60.0


def _corpus_lock(key: str) -> asyncio.Lock:
    with _LOCKS_GUARD:
        lock = _CORPUS_LOCKS.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _CORPUS_LOCKS[key] = lock
        return lock


def clear_cache(run_dir: Path | None = None) -> None:
    """测试用：清空语料缓存。不传 run_dir 则清空全部。"""
    with _LOCKS_GUARD:
        if run_dir is None:
            _CORPUS_CACHE.clear()
            _EMBED_COOLDOWN.clear()
        else:
            _CORPUS_CACHE.pop(str(run_dir), None)


_SOURCE_FILES = ("candidates.json", "analyses.json", "synthesis.json")


def _source_signature(run_dir: Path) -> tuple:
    """源文件的 (mtime_ns, size) 指纹，用于缓存失效判定。"""
    sig: list[tuple] = []
    for name in _SOURCE_FILES:
        path = run_dir / name
        try:
            stat = path.stat()
            sig.append((name, stat.st_mtime_ns, stat.st_size))
        except OSError:
            sig.append((name, 0, 0))
    return tuple(sig)


def _build_corpus(run_dir: Path) -> RunCorpus:
    passages = build_passages(run_dir)
    index = _paper_index(run_dir)
    analyses = _load_analyses(run_dir)
    doc_freq: Counter = Counter()
    total_len = 0
    for passage in passages:
        total_len += sum(passage.terms.values())
        for term in set(passage.terms):
            doc_freq[term] += 1
    avg_len = total_len / len(passages) if passages else 1.0
    return RunCorpus(
        passages=passages,
        index=index,
        analyses=analyses,
        doc_freq=doc_freq,
        avg_len=avg_len,
        sig=_source_signature(run_dir),
    )


def _get_corpus(run_dir: Path) -> RunCorpus:
    """命中缓存且源文件未变则复用，否则重建。向量是否就绪由 _ensure_embeddings 决定。"""
    key = str(run_dir)
    cached = _CORPUS_CACHE.get(key)
    sig = _source_signature(run_dir)
    if cached is not None and cached.sig == sig:
        return cached
    corpus = _build_corpus(run_dir)
    _CORPUS_CACHE[key] = corpus
    return corpus


def _tokenize(text: str) -> list[str]:
    """英文按词、中文按二元组切分，够用且不需要额外依赖。"""
    lowered = (text or "").lower()
    tokens = _ASCII.findall(lowered)
    for run in _CJK.findall(lowered):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
    return tokens


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def build_passages(run_dir: Path) -> list[Passage]:
    """把一轮任务的落盘结果整理成可检索片段。"""
    papers = _load_json(run_dir / "candidates.json") or []
    analyses = _load_json(run_dir / "analyses.json") or []
    synthesis = _load_json(run_dir / "synthesis.json") or {}

    by_uid = {
        str(item.get("uid")): item
        for item in analyses
        if isinstance(item, dict) and item.get("uid")
    }

    passages: list[Passage] = []
    for index, paper in enumerate(papers, 1):
        if not isinstance(paper, dict):
            continue
        uid = str(paper.get("uid") or "")
        title = str(paper.get("title") or "")
        if not uid or not title:
            continue
        analysis = by_uid.get(uid)
        # 优先使用 analyst 生成的中文摘要，没有则回退到 candidates.json 的英文原文
        abstract_zh = str((analysis or {}).get("abstract_zh") or "").strip() if analysis else ""
        if abstract_zh:
            abstract = abstract_zh
        else:
            abstract = str(paper.get("abstract") or "")
        venue = str(paper.get("venue") or "")
        head = f"标题：{title}｜来源：{venue or '未知'}｜发表：{paper.get('published') or '未知'}"
        body = abstract[:MAX_PASSAGE_CHARS] if abstract else "（无摘要）"
        passages.append(
            Passage(key=f"p{index}", title=title, kind="摘要", text=f"{head}\n{body}", uids=[uid])
        )

        if analysis:
            fields = [
                ("问题", analysis.get("problem")),
                ("方法", analysis.get("method")),
                ("贡献", analysis.get("contribution")),
                ("局限", analysis.get("limitations")),
                ("可复用", analysis.get("reusable")),
            ]
            detail = "\n".join(
                f"{label}：{str(value)[:220]}" for label, value in fields if value
            )
            if detail:
                passages.append(
                    Passage(
                        key=f"a{index}",
                        title=title,
                        kind="精读",
                        text=f"标题：{title}\n{detail}"[:MAX_PASSAGE_CHARS],
                        uids=[uid],
                    )
                )

    themes = (synthesis.get("themes") or []) + (synthesis.get("fields") or [])
    for index, theme in enumerate(themes, 1):
        if not isinstance(theme, dict) or not theme.get("name"):
            continue
        uids = [str(uid) for uid in theme.get("uids") or []]
        text = "\n".join(
            part
            for part in (
                f"主题：{theme.get('name')}",
                f"概述：{theme.get('summary') or ''}",
                f"趋势：{theme.get('trend') or ''}",
            )
            if part.strip()
        )
        passages.append(
            Passage(
                key=f"t{index}",
                title=str(theme.get("name")),
                kind="主题",
                text=text[:MAX_PASSAGE_CHARS],
                uids=uids,
            )
        )

    for passage in passages:
        passage.terms = Counter(_tokenize(f"{passage.title}\n{passage.text}"))
    return passages


def retrieve(
    question: str,
    passages: list[Passage],
    top_k: int = MAX_PASSAGES,
    extra_terms: list[str] | None = None,
    *,
    doc_freq: Counter | None = None,
    avg_len: float | None = None,
) -> list[tuple[float, Passage]]:
    """BM25 打分 + 片段类型权重：精读结论优先于宽泛的主题归纳。

    doc_freq / avg_len 可由 RunCorpus 预计算后传入，避免每次问答重算语料统计量。
    """
    query_terms = Counter(_tokenize(question))
    lowered = (question or "").lower()
    for zh, english in _QUERY_EXPANSIONS.items():
        if zh in lowered:
            for word in english:
                query_terms[word] += 0.8
    for term in extra_terms or []:
        for token in _tokenize(term):
            query_terms[token] += 0.9
    if not query_terms or not passages:
        return []

    if doc_freq is None:
        doc_freq = Counter()
        for passage in passages:
            for term in set(passage.terms):
                doc_freq[term] += 1
    if avg_len is None:
        total = len(passages)
        avg_len = sum(sum(p.terms.values()) for p in passages) / total or 1.0

    total = len(passages)
    k1, b = 1.2, 0.75
    bonuses = {"精读": 1.15, "摘要": 1.0, "主题": 0.8}

    scored: list[tuple[float, Passage]] = []
    for passage in passages:
        length = sum(passage.terms.values()) or 1
        score = 0.0
        for term, weight in query_terms.items():
            tf = passage.terms.get(term, 0)
            if not tf:
                continue
            idf = math.log(1 + (total - doc_freq[term] + 0.5) / (doc_freq[term] + 0.5))
            score += weight * idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * length / avg_len))
        if score > 0:
            scored.append((score * bonuses.get(passage.kind, 1.0), passage))

    scored.sort(key=lambda item: item[0], reverse=True)
    return scored[:top_k]


_RRF_K = 60
_EMBED_FILE = "embeddings.json"


def _embed_text(passage: Passage) -> str:
    return f"{passage.title}\n{passage.text}"


def _rrf_fuse(
    bm25: list[tuple[float, Passage]], dense: list[tuple[float, Passage]]
) -> list[tuple[float, Passage]]:
    """倒数排名融合：对两路排序各自的名次取倒数相加，参数无关、抗尺度差异。"""
    scores: dict[str, float] = defaultdict(float)
    by_key: dict[str, Passage] = {}
    for ranked in (bm25, dense):
        for rank, (_, passage) in enumerate(ranked):
            scores[passage.key] += 1.0 / (_RRF_K + rank + 1)
            by_key[passage.key] = passage
    fused = [(score, by_key[key]) for key, score in scores.items()]
    fused.sort(key=lambda item: item[0], reverse=True)
    return fused


def _load_persisted_embeddings(
    run_dir: Path, corpus: RunCorpus, model: str
) -> dict[str, list[float]] | None:
    """从 run_dir/embeddings.json 载入片段向量；模型或源文件指纹不符则失效。"""
    data = _load_json(run_dir / _EMBED_FILE)
    if not isinstance(data, dict):
        return None
    if data.get("model") != model:
        return None
    if tuple(data.get("sig") or ()) != corpus.sig:
        return None
    vectors = data.get("vectors")
    if not isinstance(vectors, dict):
        return None
    keys = {p.key for p in corpus.passages}
    if not keys or not keys.issubset(vectors.keys()):
        return None
    return {k: list(v) for k, v in vectors.items() if k in keys and isinstance(v, list)}


def _persist_embeddings(
    run_dir: Path, model: str, sig: tuple, vectors: dict[str, list[float]]
) -> None:
    path = run_dir / _EMBED_FILE
    payload = {"model": model, "sig": list(sig), "vectors": vectors}
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


async def _embed_query(settings: Settings, question: str) -> list[float] | None:
    try:
        async with EmbeddingClient(settings) as client:
            vecs = await client.embed([question])
        return vecs[0] if vecs else None
    except Exception:  # noqa: BLE001 - 降级为 BM25，不影响问答
        return None


async def _ensure_embeddings(corpus: RunCorpus, run_dir: Path, settings: Settings) -> bool:
    """加载/计算片段向量并落盘复用。返回是否存在可用向量；任何失败都降级为纯 BM25。

    状态约定：corpus.embeddings 仅在成功加载到非空向量时为 dict；None 表示未成功
    （未开启 / 冷却中 / 失败），以便配置变化或故障恢复后能重新尝试，不会被永久锁死。
    """
    if not settings.embedding_enabled:
        corpus.embeddings = None
        corpus.embed_model = ""
        return False
    model = settings.embedding_model
    if corpus.embeddings and corpus.embed_model == model:
        return True

    persisted = _load_persisted_embeddings(run_dir, corpus, model)
    if persisted:
        corpus.embeddings = persisted
        corpus.embed_model = model
        return True

    key = str(run_dir)
    if time.monotonic() < _EMBED_COOLDOWN.get(key, 0.0):
        corpus.embeddings = None
        corpus.embed_model = model
        return False

    texts = [_embed_text(p) for p in corpus.passages]
    try:
        async with EmbeddingClient(settings) as client:
            vecs = await client.embed(texts)
        vectors = {p.key: vec for p, vec in zip(corpus.passages, vecs) if vec}
        if not vectors:
            raise EmbeddingError("上游返回空向量")
        _persist_embeddings(run_dir, model, corpus.sig, vectors)
        corpus.embeddings = vectors
        corpus.embed_model = model
        corpus.embed_error = ""
        return True
    except Exception as exc:  # noqa: BLE001 - 降级为 BM25
        _EMBED_COOLDOWN[key] = time.monotonic() + _EMBED_COOLDOWN_SECONDS
        corpus.embeddings = None
        corpus.embed_model = model
        corpus.embed_error = f"{type(exc).__name__}: {exc}"[:160]
        return False


async def retrieve_hybrid(
    question: str,
    corpus: RunCorpus,
    settings: Settings,
    extra_terms: list[str] | None = None,
    top_k: int = MAX_PASSAGES,
) -> tuple[list[tuple[float, Passage]], str]:
    """BM25 + 向量语义融合检索；向量不可用时退回纯 BM25。返回 (排序结果, 模式)。"""
    all_bm25 = retrieve(
        question,
        corpus.passages,
        top_k=len(corpus.passages) or 1,
        extra_terms=extra_terms,
        doc_freq=corpus.doc_freq,
        avg_len=corpus.avg_len,
    )
    if not corpus.embeddings:
        return all_bm25[:top_k], "bm25"

    query_vec = await _embed_query(settings, question)
    if query_vec is None:
        return all_bm25[:top_k], "bm25"

    dense_scored: list[tuple[float, Passage]] = []
    for passage in corpus.passages:
        vec = corpus.embeddings.get(passage.key)
        if not vec:
            continue
        sim = cosine_similarity(query_vec, vec)
        if sim > 0:
            dense_scored.append((sim, passage))
    dense_scored.sort(key=lambda item: item[0], reverse=True)
    if not dense_scored:
        return all_bm25[:top_k], "bm25"

    fused = _rrf_fuse(all_bm25, dense_scored)
    return fused[:top_k], "hybrid"


def _paper_index(run_dir: Path) -> dict[str, dict]:
    papers = _load_json(run_dir / "candidates.json") or []
    index: dict[str, dict] = {}
    for paper in papers:
        if not isinstance(paper, dict) or not paper.get("uid"):
            continue
        index[str(paper["uid"])] = {
            "uid": str(paper["uid"]),
            "title": str(paper.get("title") or ""),
            "url": str(paper.get("url") or ""),
            "venue": str(paper.get("venue") or ""),
        }
    return index


def _content_terms(text: str) -> set[str]:
    return {token for token in _tokenize(text) if token not in _GENERIC_TERMS and len(token) > 1}


def _intent(question: str) -> str:
    lowered = (question or "").lower()
    for name, words in _INTENT_WORDS:
        if any(word in lowered for word in words):
            return name
    return "general"


def _load_analyses(run_dir: Path) -> list[dict]:
    raw = _load_json(run_dir / "analyses.json") or []
    return [item for item in raw if isinstance(item, dict) and item.get("uid")]


def _pick_sentences(question: str, text: str, limit: int = 2) -> str:
    query_terms = _content_terms(question) or set(_tokenize(question))
    sentences = [s.strip() for s in _SENTENCE.findall(text) if len(s.strip()) > 12]
    if not sentences:
        return text[:160]
    ranked = sorted(
        sentences,
        key=lambda s: len(query_terms & set(_tokenize(s))) / math.sqrt(len(s) + 1),
        reverse=True,
    )
    return "；".join(ranked[:limit])[:300]


def _field_answer(
    question: str,
    ranked: list[tuple[float, Passage]],
    analyses: list[dict],
    index: dict[str, dict],
) -> tuple[str, list[str]] | None:
    """规则模式下的逐篇结构化回答：按问题意图摘取方法 / 贡献 / 局限等字段。"""
    by_uid = {str(item["uid"]): item for item in analyses}
    intent = _intent(question)
    fields = _INTENT_FIELDS[intent]

    order: list[str] = []
    for _, passage in ranked:
        for uid in passage.uids:
            if uid in by_uid and uid not in order:
                order.append(uid)
    # 泛泛而问（如「这些论文的主要方法有啥差异」）时，补齐其余论文便于横向对比
    if not _content_terms(question):
        for uid in by_uid:
            if uid not in order:
                order.append(uid)

    label = {
        "method": "逐篇方法",
        "contribution": "逐篇贡献",
        "limitation": "逐篇局限",
        "evaluation": "逐篇方法与结论",
    }.get(intent, "逐篇精读")
    lines = [f"（规则模式：按本轮{label}整理，可横向对比；语义级归纳需配置模型）"]
    used: list[str] = []
    for uid in order[:6]:
        analysis = by_uid[uid]
        parts = [
            f"{text}：{str(analysis.get(key) or '').strip()[:180]}"
            for key, text in fields
            if str(analysis.get(key) or "").strip()
        ]
        if not parts:
            continue
        title = index.get(uid, {}).get("title") or uid
        lines.append(f"- 「{title[:80]}」" + "；".join(parts))
        used.append(uid)

    if not used:
        return None
    return "\n".join(lines)[:MAX_ANSWER_CHARS], used


def _extractive(
    question: str, ranked: list[tuple[float, Passage]], index: dict[str, dict]
) -> tuple[str, list[str]]:
    if not ranked:
        return "本次检索的论文与分析中没有找到与该问题相关的内容，可以换个问法或扩大回溯窗口后重跑。", []
    # 有论文级片段时不再用宽泛的主题归纳凑数
    paper_level = [item for item in ranked if item[1].kind != "主题"]
    picked = (paper_level or ranked)[:3]
    lines = ["（规则模式：以下为资料中最相关的原文摘录）"]
    uids: list[str] = []
    for _, passage in picked:
        snippet = _pick_sentences(question, passage.text)
        lines.append(f"- 「{passage.title}」（{passage.kind}）：{snippet}")
        for uid in passage.uids:
            if uid in index and uid not in uids:
                uids.append(uid)
    return "\n".join(lines)[:MAX_ANSWER_CHARS], uids[:8]


def _prompt(question: str, ranked: list[tuple[float, Passage]]) -> str:
    blocks = []
    for index, (_, passage) in enumerate(ranked, 1):
        uids = "、".join(passage.uids) or "无"
        blocks.append(
            f"[{index}] {passage.title}（{passage.kind}，uid={uids}）\n{passage.text}"
        )
    return "资料：\n" + "\n\n".join(blocks) + f"\n\n问题：{question}"


def _collect_citations(
    uids: list[str], index: dict[str, dict], fallback: list[Passage]
) -> list[dict]:
    ordered: list[str] = []
    for uid in uids:
        if uid in index and uid not in ordered:
            ordered.append(uid)
    if not ordered:
        for passage in fallback:
            for uid in passage.uids:
                if uid in index and uid not in ordered:
                    ordered.append(uid)
    return [index[uid] for uid in ordered[:8]]


def _rule_answer(
    question: str,
    ranked: list[tuple[float, Passage]],
    analyses: list[dict],
    index: dict[str, dict],
) -> dict:
    structured = _field_answer(question, ranked, analyses, index) if analyses else None
    if structured:
        text, uids = structured
    else:
        text, uids = _extractive(question, ranked, index)
    return {
        "answer": text,
        "mode": "rule",
        "citations": _collect_citations(uids, index, []),
    }


async def _expand(client: LLMClient, question: str) -> list[str]:
    """中文提问转英文关键词，提升英文论文的召回。失败时静默跳过。"""
    try:
        data = await asyncio.wait_for(
            client.json(_EXPAND_SYSTEM, question, temperature=0), timeout=20
        )
    except Exception:
        return []
    keywords = data.get("keywords") if isinstance(data, dict) else None
    if not isinstance(keywords, list):
        return []
    return [str(word).strip() for word in keywords if str(word).strip()][:8]


async def answer(question: str, run_dir: Path, settings: Settings) -> dict:
    """先检索再作答：模型可用时生成式回答，否则返回抽取式摘录。

    语料（片段 / 索引 / BM25 统计量）按 run 缓存，避免每次问答重读落盘文件；
    启用向量检索时片段向量落盘复用，编码失败自动降级为纯 BM25，不影响问答可用性。
    """
    question = (question or "").strip()
    if not question:
        return {
            "answer": "请输入问题。",
            "mode": "rule",
            "citations": [],
            "retrieval": "bm25",
        }

    async with _corpus_lock(str(run_dir)):
        corpus = _get_corpus(run_dir)
        await _ensure_embeddings(corpus, run_dir, settings)

    passages = corpus.passages
    index = corpus.index
    analyses = corpus.analyses
    client = LLMClient(settings) if settings.llm_enabled else None
    retrieval_mode = "bm25"
    try:
        extra = await _expand(client, question) if client else []
        ranked, retrieval_mode = await retrieve_hybrid(
            question, corpus, settings, extra_terms=extra
        )
        if client is not None and not ranked and analyses:
            # 检索没命中时给模型一份按精读顺序排列的论文片段，避免空资料
            order = [str(item["uid"]) for item in analyses]
            paper_level = [p for p in passages if p.kind != "主题"]
            paper_level.sort(
                key=lambda p: order.index(p.uids[0]) if p.uids and p.uids[0] in order else len(order)
            )
            ranked = [(0.0, passage) for passage in paper_level[:MAX_PASSAGES]]

        if not ranked and not analyses:
            return {
                "answer": "本次检索的论文与分析中没有找到与该问题相关的内容，可以换个问法，或扩大回溯窗口后重跑任务。",
                "mode": "rule",
                "citations": [],
                "retrieval": retrieval_mode,
            }

        if client is None:
            result = _rule_answer(question, ranked, analyses, index)
            result["retrieval"] = retrieval_mode
            return result

        try:
            data = await asyncio.wait_for(
                client.json(_SYSTEM, _prompt(question, ranked)), timeout=LLM_TIMEOUT
            )
        except Exception as exc:  # 模型异常时退回抽取式，不影响问答可用性
            fallback = _rule_answer(question, ranked, analyses, index)
            fallback["error"] = f"{type(exc).__name__}: {exc}"[:160]
            fallback["retrieval"] = retrieval_mode
            return fallback

        if not isinstance(data, dict):
            data = {}
        text = str(data.get("answer") or "").strip()
        if not text:
            text, _ = _extractive(question, ranked, index)
        raw_uids = data.get("citations") or []
        if isinstance(raw_uids, str):
            raw_uids = [raw_uids]
        uids = [str(uid) for uid in raw_uids if isinstance(uid, (str, int))]
        return {
            "answer": text[:MAX_ANSWER_CHARS],
            "mode": "llm",
            "citations": _collect_citations(uids, index, [p for _, p in ranked]),
            "insufficient": bool(data.get("insufficient")),
            "retrieval": retrieval_mode,
        }
    finally:
        if client is not None:
            await client.close()
