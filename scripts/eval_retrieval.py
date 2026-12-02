"""离线检索评测脚本（QASPER dev）。

把 QASPER 每篇论文的全文章节段落当作固定语料，用官方 evidence 段落标注做
qrels，评估 AgentPulse 的片段检索效果：

- bm25   ：纯 BM25 + 片段类型权重（默认，不需要任何 API Key）
- hybrid ：BM25 + 向量语义 + RRF 融合（需要向量服务 Key）

输出 Recall@5/10/20、MRR@10、nDCG@10，并汇总每题实际走的检索模式。

用法（在 AgentPulse 目录下执行）：

    # 纯 BM25 全量评测
    .\\.venv\\Scripts\\python.exe scripts/eval_retrieval.py

    # 混合检索对比（先设置后端向量 Key）
    $env:EMBEDDING_API_KEY = "sk-..."
    .\\.venv\\Scripts\\python.exe scripts/eval_retrieval.py --mode both

    # 快速冒烟：只取前 20 篇论文、每题抽样 50
    .\\.venv\\Scripts\\python.exe scripts/eval_retrieval.py --limit-papers 20 --max-questions 50

    # 用本地已下载的 QASPER JSON
    .\\.venv\\Scripts\\python.exe scripts/eval_retrieval.py --data D:\\data\\qasper-dev-v0.3.json --out eval.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import random
import re
import sys
import tarfile
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from agentpulse.core.config import Settings  # noqa: E402
from agentpulse.core.models import Concept, Paper  # noqa: E402
from agentpulse.infra.embeddings import EmbeddingClient  # noqa: E402
from agentpulse.pipeline import qa, scoring  # noqa: E402
from agentpulse.pipeline.qa import Passage, RunCorpus  # noqa: E402

# 官方单文件 JSON 不公开下载，train-dev 压缩包可直接拉取，解出 dev 即可
QASPER_DEV_ARCHIVE_URL = (
    "https://qasper-dataset.s3.us-west-2.amazonaws.com/qasper-train-dev-v0.3.tgz"
)
DEV_MEMBER = "qasper-dev-v0.3.json"
DEFAULT_DATA = Path.home() / ".cache" / "agentpulse-eval" / DEV_MEMBER
RECALL_KS = (5, 10, 20)
METRIC_KEYS = [f"recall@{k}" for k in RECALL_KS] + ["mrr@10", "ndcg@10"]


# ---------------------------------------------------------------------------
# 数据加载
# ---------------------------------------------------------------------------


def ensure_dataset(path: Path) -> Path:
    """本地没有就下载官方压缩包，只解出 dev 标注 JSON（约几 MB）。"""
    if path.exists() and path.stat().st_size > 0:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    archive = path.with_suffix(".tgz")
    print(f"下载数据集：{QASPER_DEV_ARCHIVE_URL}")
    with httpx.stream(
        "GET", QASPER_DEV_ARCHIVE_URL, follow_redirects=True, timeout=300
    ) as resp:
        resp.raise_for_status()
        with archive.open("wb") as fh:
            for chunk in resp.iter_bytes():
                fh.write(chunk)
    print("解压 dev 标注 ...")
    with tarfile.open(archive, "r:gz") as tar:
        member = next(
            (
                item
                for item in tar.getmembers()
                if item.name == DEV_MEMBER or item.name.endswith("/" + DEV_MEMBER)
            ),
            None,
        )
        if member is None:
            raise SystemExit(f"压缩包中未找到 {DEV_MEMBER}")
        source = tar.extractfile(member)
        if source is None:
            raise SystemExit(f"无法读取压缩包中的 {DEV_MEMBER}")
        path.write_bytes(source.read())
    archive.unlink(missing_ok=True)
    print(f"已保存：{path}")
    return path


def load_dataset(path: Path) -> dict[str, dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"QASPER 数据格式异常：期望 dict，实际 {type(data).__name__}")
    return data


# ---------------------------------------------------------------------------
# 语料构建
# ---------------------------------------------------------------------------


def _normalize(text: str) -> str:
    return " ".join(str(text or "").split())


def build_paper_corpus(
    paper_id: str, paper: dict
) -> tuple[RunCorpus, dict[str, list[str]]]:
    """把单篇论文的章节段落转成 Passage 语料。

    QASPER dev 的 full_text 是 [{section_name, paragraphs: [str]}...]，
    evidence 标注是段落原文，故返回「规范化段落文本 -> 片段 key」映射用于对齐。
    """
    sections = paper.get("full_text") or []
    passages: list[Passage] = []
    text_to_keys: dict[str, list[str]] = {}
    for si, section in enumerate(sections):
        if not isinstance(section, dict):
            continue
        name = str(section.get("section_name") or "") or "正文"
        for pi, raw in enumerate(section.get("paragraphs") or []):
            text = str(raw or "").strip()
            key = f"{paper_id}::s{si}::p{pi}"
            passages.append(
                Passage(key=key, title=name, kind="段落", text=text or "（空段落）", uids=[paper_id])
            )
            normalized = _normalize(text)
            if normalized:
                text_to_keys.setdefault(normalized, []).append(key)

    doc_freq: Counter = Counter()
    total_len = 0
    for passage in passages:
        passage.terms = Counter(qa._tokenize(f"{passage.title}\n{passage.text}"))
        total_len += sum(passage.terms.values())
        for term in set(passage.terms):
            doc_freq[term] += 1
    avg_len = total_len / len(passages) if passages else 1.0

    corpus = RunCorpus(
        passages=passages,
        index={},
        analyses=[],
        doc_freq=doc_freq,
        avg_len=avg_len,
        sig=(),
    )
    return corpus, text_to_keys


def extract_evidence(item: dict) -> list[str]:
    """取出该题所有标注版本的 evidence 段落原文（兼容字符串与结构化两种写法）。"""
    entries: list[Any] = []
    for answer in item.get("answers") or []:
        if not isinstance(answer, dict):
            continue
        direct = answer.get("evidence")
        if isinstance(direct, list):
            entries.extend(direct)
        payload = answer.get("answer")
        if isinstance(payload, dict):
            nested = payload.get("evidence")
            if isinstance(nested, list):
                entries.extend(nested)
    top = item.get("evidence")
    if isinstance(top, list):
        entries.extend(top)

    texts: list[str] = []
    for entry in entries:
        if isinstance(entry, str):
            texts.append(entry)
        elif isinstance(entry, dict):
            # 兼容结构化写法（section_name + paragraph_numbers）时退化为空，见 gold_keys
            continue
    return texts


def gold_keys(item: dict, text_to_keys: dict[str, list[str]]) -> set[str]:
    keys: set[str] = set()
    for text in extract_evidence(item):
        normalized = _normalize(text)
        if not normalized:
            continue
        exact = text_to_keys.get(normalized)
        if exact:
            keys.update(exact)
            continue
        # 标注偶有截断/拼接差异，退化为前缀匹配
        for passage_text, passage_keys in text_to_keys.items():
            if passage_text.startswith(normalized) or normalized.startswith(passage_text):
                keys.update(passage_keys)
    return keys


# ---------------------------------------------------------------------------
# 指标
# ---------------------------------------------------------------------------


def recall_at(ranked: list[str], gold: set[str], k: int) -> float:
    if not gold:
        return 0.0
    return len(set(ranked[:k]) & gold) / len(gold)


def mrr_at(ranked: list[str], gold: set[str], k: int) -> float:
    for rank, key in enumerate(ranked[:k], 1):
        if key in gold:
            return 1.0 / rank
    return 0.0


def ndcg_at(ranked: list[str], gold: set[str], k: int) -> float:
    dcg = sum(
        1.0 / math.log2(rank + 1) for rank, key in enumerate(ranked[:k], 1) if key in gold
    )
    ideal = sum(1.0 / math.log2(rank + 1) for rank in range(1, min(len(gold), k) + 1))
    return dcg / ideal if ideal else 0.0


def score(ranked: list[str], gold: set[str], top_k: int) -> dict[str, float]:
    result = {f"recall@{k}": recall_at(ranked, gold, k) for k in RECALL_KS}
    result["mrr@10"] = mrr_at(ranked, gold, 10)
    result["ndcg@10"] = ndcg_at(ranked, gold, 10)
    result["recall@all"] = recall_at(ranked, gold, top_k)
    return result


# ---------------------------------------------------------------------------
# 评测主流程
# ---------------------------------------------------------------------------


async def build_embeddings(
    corpus: RunCorpus, settings: Settings, batch_size: int
) -> None:
    """按批编码片段向量，灌入 RunCorpus 供 retrieve_hybrid 使用。"""
    texts = [qa._embed_text(passage) for passage in corpus.passages]
    vectors: dict[str, list[float]] = {}
    async with EmbeddingClient(settings) as client:
        for start in range(0, len(texts), batch_size):
            chunk = texts[start : start + batch_size]
            encoded = await client.embed(chunk)
            for passage, vec in zip(corpus.passages[start : start + batch_size], encoded):
                if vec:
                    vectors[passage.key] = vec
    if not vectors:
        raise RuntimeError("向量服务返回空向量，无法进行混合检索评测")
    corpus.embeddings = vectors
    corpus.embed_model = settings.embedding_model


async def evaluate(dataset: dict[str, dict], args: argparse.Namespace) -> dict:
    paper_ids = sorted(dataset)
    if args.limit_papers:
        paper_ids = paper_ids[: args.limit_papers]

    candidates: list[tuple[str, str, dict]] = []
    for pid in paper_ids:
        qas = dataset[pid].get("qas") or []
        if not isinstance(qas, list):
            continue
        for item in qas:
            if not isinstance(item, dict) or not str(item.get("question") or "").strip():
                continue
            qid = str(item.get("question_id") or len(candidates))
            candidates.append((pid, qid, item))

    if args.max_questions and len(candidates) > args.max_questions:
        candidates = random.Random(args.seed).sample(candidates, args.max_questions)
        candidates.sort(key=lambda row: (row[0], row[1]))

    if not candidates:
        raise SystemExit("没有可评测的问题，请检查数据集或过滤参数")

    built: dict[str, tuple[RunCorpus, dict[str, list[str]]]] = {}
    questions: list[tuple[str, str, dict, set[str]]] = []
    for pid, qid, item in candidates:
        if pid not in built:
            built[pid] = build_paper_corpus(pid, dataset[pid])
        corpus, text_to_keys = built[pid]
        gold = gold_keys(item, text_to_keys)
        if gold:
            questions.append((pid, qid, item, gold))

    if not questions:
        raise SystemExit("所有问题都没有可对齐的 evidence 标注，无法计算指标")

    settings = Settings()
    if args.embedding_api_key:
        settings = settings.model_copy(update={"embedding_api_key": args.embedding_api_key})
    if args.embedding_model:
        settings = settings.model_copy(update={"embedding_model": args.embedding_model})
    if args.embedding_base_url:
        settings = settings.model_copy(
            update={"embedding_base_url": args.embedding_base_url}
        )

    modes = ["bm25", "hybrid"] if args.mode == "both" else [args.mode]
    if "hybrid" in modes:
        if not settings.embedding_enabled:
            raise SystemExit(
                "混合检索需要向量服务：请设置环境变量 EMBEDDING_API_KEY，"
                "或传 --embedding-api-key；只想评估纯 BM25 时用 --mode bm25"
            )
        used_papers = {pid for pid, _, _, _ in questions}
        for index, pid in enumerate(sorted(used_papers), 1):
            corpus = built[pid][0]
            print(f"  编码论文 {index}/{len(used_papers)}：{pid}（{len(corpus.passages)} 段）")
            await build_embeddings(corpus, settings, args.batch_size)

    top_k = max(args.top_k, max(RECALL_KS))
    scores: dict[str, list[dict[str, float]]] = {mode: [] for mode in modes}
    actual_modes: Counter = Counter()
    per_question: list[dict] = []

    for pid, qid, item, gold in questions:
        corpus = built[pid][0]
        question = str(item.get("question")).strip()
        entry: dict[str, Any] = {"paper": pid, "question_id": str(qid), "gold": len(gold)}

        if "bm25" in modes:
            ranked = qa.retrieve(
                question,
                corpus.passages,
                top_k=top_k,
                doc_freq=corpus.doc_freq,
                avg_len=corpus.avg_len,
            )
            keys = [passage.key for _, passage in ranked]
            metrics = score(keys, gold, top_k)
            scores["bm25"].append(metrics)
            entry["bm25"] = metrics

        if "hybrid" in modes:
            ranked_h, actual = await qa.retrieve_hybrid(
                question, corpus, settings, top_k=top_k
            )
            actual_modes[actual] += 1
            keys = [passage.key for _, passage in ranked_h]
            metrics = score(keys, gold, top_k)
            scores["hybrid"].append(metrics)
            entry["hybrid"] = metrics
            entry["actual_mode"] = actual

        per_question.append(entry)

    summary = {
        mode: {key: _mean([row[key] for row in rows]) for key in METRIC_KEYS}
        for mode, rows in scores.items()
        if rows
    }
    used_pids = {pid for pid, _, _, _ in questions}
    return {
        "dataset": "qasper-dev-v0.3",
        "papers": len(used_pids),
        "corpus_passages": sum(len(built[pid][0].passages) for pid in used_pids),
        "questions": len(questions),
        "top_k": top_k,
        "mode": args.mode,
        "summary": summary,
        "actual_modes": dict(actual_modes),
        "per_question": per_question,
    }


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def print_report(result: dict) -> None:
    print()
    print(
        f"QASPER dev：论文 {result['papers']} 篇 · 语料 {result['corpus_passages']} 段 · "
        f"问题 {result['questions']} 道 · top_k={result['top_k']}"
    )
    header = f"{'模式':<8}{'题数':>6}" + "".join(
        f"{name:>12}" for name in METRIC_KEYS
    )
    print(header)
    print("-" * len(header))
    order = ["bm25", "hybrid"]
    rows = result["summary"]
    for mode in order:
        if mode not in rows:
            continue
        values = rows[mode]
        line = f"{mode:<8}{result['questions']:>6}" + "".join(
            f"{values[name]:>12.4f}" for name in METRIC_KEYS
        )
        print(line)
    if result["actual_modes"]:
        detail = "、".join(f"{k}={v}" for k, v in sorted(result["actual_modes"].items()))
        print(f"\nhybrid 实际检索模式分布：{detail}")


# ---------------------------------------------------------------------------
# 论文级排序评测（多概念受控基准）
# ---------------------------------------------------------------------------


def _clean_text(text: object) -> str:
    """去掉 QASPER 摘要里的 BIBREF 等噪声标记。"""
    cleaned = re.sub(r"(?:BIBREF|TABREF|FIGREF)\d+", " ", str(text or ""))
    return re.sub(r"\s+", " ", cleaned).strip()


def _content_tokens(text: str) -> list[str]:
    return [token for token in scoring.tokenize(_clean_text(text)) if len(token) > 2]


def _paper_concepts(title: str) -> list[Concept]:
    """从标题抽取两个不重叠的关键短语，模拟 planner 给出的多概念需求。"""
    tokens = _content_tokens(title)
    if len(tokens) < 4:
        return []
    first, second = tokens[:2], tokens[2:4]
    if set(first) == set(second):
        return []
    return [
        Concept(name="标题概念1", terms=[" ".join(first)]),
        Concept(name="标题概念2", terms=[" ".join(second)]),
    ]


def evaluate_paper_ranking(dataset: dict[str, dict], args: argparse.Namespace) -> dict:
    """在 QASPER 论文集合上对比旧（并集词覆盖）与新（概念命中）排序。

    查询由论文标题的两个关键短语组成（受控构造），候选池取与概念有词重叠的论文，
    金标为标题来源论文。它不替代官方 qrels，但能回归验证概念排序是否劣化。
    """
    papers: list[Paper] = []
    for pid in sorted(dataset)[: args.limit_papers or None]:
        raw = dataset[pid]
        title = _clean_text(raw.get("title"))
        if not title:
            continue
        papers.append(
            Paper(uid=pid, source="arxiv", title=title, abstract=_clean_text(raw.get("abstract")))
        )

    doc_tokens = {
        paper.uid: set(_content_tokens(paper.title)) | set(_content_tokens(paper.abstract))
        for paper in papers
    }
    samples = [
        (paper, concepts)
        for paper in papers
        for concepts in [_paper_concepts(paper.title)]
        if len(concepts) == 2
    ]

    summary: dict[str, dict] = {}
    for mode in ("legacy", "legacy_brief", "concept"):
        rows: list[dict[str, float]] = []
        for gold, concepts in samples:
            concept_tokens = {
                token for concept in concepts for term in concept.terms
                for token in _content_tokens(term)
            }
            pool = [paper for paper in papers if doc_tokens[paper.uid] & concept_tokens]
            if all(paper.uid != gold.uid for paper in pool):
                pool.append(gold)

            if mode == "legacy":
                # 旧逻辑：把概念词直接当 topic（短查询，最有利的情形）
                topic = " ".join(term for concept in concepts for term in concept.terms)
                ranked = scoring.rank(pool, topic, [], [], date.today(), 10)
            elif mode == "legacy_brief":
                # 旧逻辑 + 真实输入形态：中文自然语言需求混入大量中文虚词，稀释并集覆盖率
                topic = (
                    f"我想找{concepts[0].terms[0]}和{concepts[1].terms[0]}"
                    "结合的文章，优先最近一年的工作"
                )
                ranked = scoring.rank(pool, topic, [], [], date.today(), 10)
            else:
                ranked = scoring.rank(
                    pool, "", [], [], date.today(), 10, concepts=concepts
                )
            uids = [paper.uid for paper in ranked]
            position = uids.index(gold.uid) + 1 if gold.uid in uids else None
            matched = next(
                (
                    paper.score_detail.get("concepts", 0.0)
                    for paper in ranked
                    if paper.uid == gold.uid
                ),
                0.0,
            )
            rows.append(
                {
                    "mrr@10": 1.0 / position if position and position <= 10 else 0.0,
                    "hit@1": 1.0 if position == 1 else 0.0,
                    "hit@5": 1.0 if position and position <= 5 else 0.0,
                    "hit@10": 1.0 if position and position <= 10 else 0.0,
                    "matched": float(matched),
                    "pool": float(len(pool)),
                }
            )

        keys = ("mrr@10", "hit@1", "hit@5", "hit@10", "matched", "pool")
        summary[mode] = {key: _mean([row[key] for row in rows]) for key in keys}
        summary[mode]["queries"] = float(len(rows))

    return {
        "benchmark": "qasper-title-concepts",
        "papers": len(papers),
        "queries": len(samples),
        "summary": summary,
    }


def print_paper_ranking(result: dict) -> None:
    print()
    print(
        f"QASPER 论文级排序（构造基准）：论文 {result['papers']} 篇 · "
        f"查询 {result['queries']} 条"
    )
    print(
        "说明：查询=标题关键短语组成的双概念需求；候选池=与概念有词重叠的论文；"
        "非官方 qrels，仅用于回归对比"
    )
    header = (
        f"{'模式':<10}{'MRR@10':>10}{'Hit@1':>9}{'Hit@5':>9}{'Hit@10':>9}"
        f"{'平均命中概念':>14}{'平均候选池':>12}"
    )
    print(header)
    print("-" * len(header))
    labels = {
        "legacy": "旧:短查询",
        "legacy_brief": "旧:中文需求",
        "concept": "新:概念命中",
    }
    for mode in ("legacy", "legacy_brief", "concept"):
        values = result["summary"].get(mode)
        if not values:
            continue
        print(
            f"{labels[mode]:<10}{values['mrr@10']:>10.4f}{values['hit@1']:>9.4f}"
            f"{values['hit@5']:>9.4f}{values['hit@10']:>9.4f}"
            f"{values['matched']:>14.4f}{values['pool']:>12.1f}"
        )


# ---------------------------------------------------------------------------
# 站内多概念排序基准（build_ranking_benchmark.py 产出）
# ---------------------------------------------------------------------------


def _binary_metrics(ranked: list[Paper], labels: dict[str, int], k: int = 10) -> dict:
    ordered = [labels.get(paper.uid, 0) for paper in ranked]
    total_relevant = sum(labels.values())
    hits = sum(ordered[:k])
    dcg = sum(rel / math.log2(index + 2) for index, rel in enumerate(ordered[:k]))
    ideal = sum(1 / math.log2(index + 2) for index in range(min(total_relevant, k)))
    first = next((index + 1 for index, rel in enumerate(ordered) if rel), None)
    return {
        "ndcg@10": dcg / ideal if ideal else 0.0,
        "mrr@10": 1.0 / first if first and first <= 10 else 0.0,
        "recall@10": hits / total_relevant if total_relevant else 0.0,
        "precision@10": hits / min(k, len(ordered)) if ordered else 0.0,
    }


def evaluate_in_domain_ranking(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    today = date.today()
    rows: list[dict] = []
    for item in data.get("queries") or []:
        concepts = [Concept(**raw) for raw in item.get("concepts") or []]
        candidates = item.get("candidates") or []
        papers: list[Paper] = []
        labels: dict[str, int] = {}
        for raw in candidates:
            published = raw.get("published")
            papers.append(
                Paper(
                    uid=raw["uid"],
                    source="openalex",
                    title=raw.get("title") or "",
                    abstract=raw.get("abstract") or "",
                    venue=raw.get("venue") or "",
                    published=date.fromisoformat(published) if published else None,
                )
            )
            labels[raw["uid"]] = int(raw.get("relevant") or 0)
        if not papers:
            continue

        # 旧逻辑：topic 是整段中文需求，queries 是 planner 给出的词；无概念约束
        old_topic = item.get("query") or " ".join(
            term for concept in concepts for term in concept.terms
        )
        old = scoring.rank(
            papers,
            old_topic,
            [],
            [term for concept in concepts for term in concept.terms],
            today,
            len(papers),
        )
        new = scoring.rank(papers, "", [], [], today, len(papers), concepts=concepts)
        rows.append(
            {
                "query": item.get("id") or item.get("query"),
                "candidates": len(papers),
                "relevant": sum(labels.values()),
                "old": _binary_metrics(old, labels),
                "new": _binary_metrics(new, labels),
            }
        )

    keys = ("ndcg@10", "mrr@10", "recall@10", "precision@10")
    summary = {
        mode: {key: _mean([row[mode][key] for row in rows]) for key in keys}
        for mode in ("old", "new")
    }
    return {
        "benchmark": data.get("label_rule", "in-domain"),
        "queries": len(rows),
        "avg_candidates": _mean([row["candidates"] for row in rows]),
        "avg_relevant": _mean([row["relevant"] for row in rows]),
        "summary": summary,
        "per_query": rows,
    }


def print_in_domain_ranking(result: dict) -> None:
    print()
    print(
        f"站内多概念排序基准：{result['queries']} 条查询 · "
        f"平均候选 {result['avg_candidates']:.1f} 篇 · 平均相关 {result['avg_relevant']:.1f} 篇"
    )
    print("标注规则：每个概念至少一个同义词出现在标题或摘要中")
    header = f"{'模式':<12}{'nDCG@10':>10}{'MRR@10':>10}{'Recall@10':>12}{'Precision@10':>14}"
    print(header)
    print("-" * len(header))
    labels = {"old": "旧:并集词", "new": "新:概念命中"}
    for mode in ("old", "new"):
        values = result["summary"][mode]
        print(
            f"{labels[mode]:<12}{values['ndcg@10']:>10.4f}{values['mrr@10']:>10.4f}"
            f"{values['recall@10']:>12.4f}{values['precision@10']:>14.4f}"
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="用 QASPER dev 评测片段检索（BM25/混合）或论文级多概念排序"
    )
    parser.add_argument(
        "--paper-ranking", action="store_true", help="评测论文级多概念排序（对比旧/新排序）"
    )
    parser.add_argument(
        "--ranking-benchmark",
        type=Path,
        default=None,
        help="站内多概念排序基准 JSON（由 build_ranking_benchmark.py 生成）",
    )
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA, help="QASPER dev JSON 路径")
    parser.add_argument(
        "--mode", choices=("bm25", "hybrid", "both"), default="bm25", help="评测模式"
    )
    parser.add_argument("--top-k", type=int, default=20, help="每题的排序深度（至少 20）")
    parser.add_argument("--limit-papers", type=int, default=0, help="只取前 N 篇论文（0=全部）")
    parser.add_argument("--max-questions", type=int, default=0, help="抽样 N 道题（0=全部）")
    parser.add_argument("--seed", type=int, default=42, help="抽样随机种子")
    parser.add_argument("--batch-size", type=int, default=64, help="向量编码批大小")
    parser.add_argument("--embedding-api-key", default="", help="临时覆盖 EMBEDDING_API_KEY")
    parser.add_argument("--embedding-model", default="", help="临时覆盖向量模型名")
    parser.add_argument("--embedding-base-url", default="", help="临时覆盖向量服务端点")
    parser.add_argument("--out", type=Path, default=None, help="把结果写入 JSON 文件")
    parser.add_argument("--no-download", action="store_true", help="本地缺数据时报错而不是下载")
    return parser.parse_args(argv)


async def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.no_download and not args.data.exists():
        raise SystemExit(f"数据文件不存在：{args.data}")
    path = args.data if args.no_download else ensure_dataset(args.data)
    dataset = load_dataset(path)

    if args.ranking_benchmark:
        if not args.ranking_benchmark.exists():
            raise SystemExit(f"基准文件不存在：{args.ranking_benchmark}")
        result = evaluate_in_domain_ranking(args.ranking_benchmark)
        print_in_domain_ranking(result)
    elif args.paper_ranking:
        result = evaluate_paper_ranking(dataset, args)
        print_paper_ranking(result)
    else:
        result = await evaluate(dataset, args)
        print_report(result)

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n结果已写入：{args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
