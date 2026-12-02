"""构建站内多概念排序基准（真实论文 + 客观相关性规则）。

对每条“两个概念结合”的中文需求，从 OpenAlex 分别检索两个概念各取一批真实论文，
合并去重后按规则标注：

    relevant = 两个概念都出现在标题或摘要中（任一英文同义词命中即可）

产出可直接供 `scripts/eval_retrieval.py --ranking-benchmark` 对比新旧排序。
标注是可复核的客观规则，`relevant` 字段可在 JSON 中人工修正。

用法：
    .\\.venv\\Scripts\\python.exe scripts/build_ranking_benchmark.py
    .\\.venv\\Scripts\\python.exe scripts/build_ranking_benchmark.py --per-term 30 --out tests/data/ranking_benchmark.json
"""

from __future__ import annotations

import argparse
import asyncio
import html
import json
import re
import sys
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from agentpulse.core.models import Concept, Paper  # noqa: E402
from agentpulse.infra.http import HttpClient  # noqa: E402
from agentpulse.infra.sources import (  # noqa: E402
    search_arxiv,
    search_openalex,
    search_semantic_scholar,
)
from agentpulse.pipeline import scoring  # noqa: E402

DEFAULT_OUT = ROOT / "tests" / "data" / "ranking_benchmark.json"
CUTOFF = date(2018, 1, 1)

# 20 条“概念 A + 概念 B 结合”的站内需求，覆盖 AgentPulse 的主要检索场景
QUERIES: list[dict] = [
    {
        "id": "speculative-opd",
        "query": "找把投机采样和 OPD（on-policy distillation）结合使用的方法类论文",
        "concepts": [
            {"name": "投机采样", "terms": ["speculative decoding", "speculative sampling"]},
            {"name": "OPD", "terms": ["on-policy distillation"]},
        ],
    },
    {
        "id": "rag-kg",
        "query": "检索增强生成结合知识图谱的工作",
        "concepts": [
            {"name": "检索增强生成", "terms": ["retrieval augmented generation", "RAG"]},
            {"name": "知识图谱", "terms": ["knowledge graph", "knowledge graphs"]},
        ],
    },
    {
        "id": "multiagent-tool",
        "query": "多智能体协作和工具调用结合的系统",
        "concepts": [
            {"name": "多智能体", "terms": ["multi-agent", "multi agent"]},
            {"name": "工具调用", "terms": ["tool use", "tool learning", "function calling"]},
        ],
    },
    {
        "id": "cot-rl",
        "query": "思维链和强化学习结合的推理方法",
        "concepts": [
            {"name": "思维链", "terms": ["chain-of-thought", "chain of thought"]},
            {"name": "强化学习", "terms": ["reinforcement learning"]},
        ],
    },
    {
        "id": "diffusion-t2i",
        "query": "扩散模型做文生图的工作",
        "concepts": [
            {"name": "扩散模型", "terms": ["diffusion model", "diffusion models"]},
            {"name": "文生图", "terms": ["text-to-image", "text to image"]},
        ],
    },
    {
        "id": "fl-dp",
        "query": "联邦学习结合差分隐私的隐私保护方案",
        "concepts": [
            {"name": "联邦学习", "terms": ["federated learning"]},
            {"name": "差分隐私", "terms": ["differential privacy"]},
        ],
    },
    {
        "id": "gnn-recsys",
        "query": "图神经网络用于推荐系统",
        "concepts": [
            {"name": "图神经网络", "terms": ["graph neural network", "graph neural networks"]},
            {"name": "推荐系统", "terms": ["recommender system", "recommendation system"]},
        ],
    },
    {
        "id": "vlm-embodied",
        "query": "视觉语言模型结合具身智能体的研究",
        "concepts": [
            {"name": "视觉语言模型", "terms": ["vision-language model", "vision language model"]},
            {"name": "具身智能体", "terms": ["embodied agent", "embodied agents"]},
        ],
    },
    {
        "id": "lora-quant",
        "query": "LoRA 和量化结合的高效微调",
        "concepts": [
            {"name": "LoRA", "terms": ["LoRA", "low-rank adaptation"]},
            {"name": "量化", "terms": ["quantization", "quantized"]},
        ],
    },
    {
        "id": "prompt-fewshot",
        "query": "提示工程和少样本学习结合的技巧",
        "concepts": [
            {"name": "提示工程", "terms": ["prompt engineering", "prompting"]},
            {"name": "少样本学习", "terms": ["few-shot learning", "few shot learning"]},
        ],
    },
    {
        "id": "contrastive-sbert",
        "query": "对比学习训练句向量的方法",
        "concepts": [
            {"name": "对比学习", "terms": ["contrastive learning"]},
            {"name": "句向量", "terms": ["sentence embedding", "sentence embeddings"]},
        ],
    },
    {
        "id": "longctx-attention",
        "query": "长上下文建模和注意力机制优化",
        "concepts": [
            {"name": "长上下文", "terms": ["long context", "long-context"]},
            {"name": "注意力机制", "terms": ["attention mechanism", "self-attention"]},
        ],
    },
    {
        "id": "codegen-unittest",
        "query": "代码生成结合单元测试的方法",
        "concepts": [
            {"name": "代码生成", "terms": ["code generation"]},
            {"name": "单元测试", "terms": ["unit test", "unit testing"]},
        ],
    },
    {
        "id": "rlhf-dpo",
        "query": "RLHF 和偏好优化结合的对齐工作",
        "concepts": [
            {"name": "RLHF", "terms": ["RLHF", "reinforcement learning from human feedback"]},
            {"name": "偏好优化", "terms": ["preference optimization", "DPO"]},
        ],
    },
    {
        "id": "moe-inference",
        "query": "混合专家模型和推理效率优化",
        "concepts": [
            {"name": "混合专家", "terms": ["mixture of experts", "MoE"]},
            {"name": "推理效率", "terms": ["inference efficiency", "efficient inference"]},
        ],
    },
    {
        "id": "rerank-llm",
        "query": "大模型做文档重排序",
        "concepts": [
            {"name": "文档重排序", "terms": ["document reranking", "passage reranking"]},
            {"name": "大模型", "terms": ["large language model", "LLM"]},
        ],
    },
    {
        "id": "multimodal-retrieval",
        "query": "多模态检索和视觉语言模型结合",
        "concepts": [
            {"name": "多模态检索", "terms": ["multimodal retrieval", "multi-modal retrieval"]},
            {"name": "视觉语言模型", "terms": ["vision-language model", "vision language model"]},
        ],
    },
    {
        "id": "timeseries-fm",
        "query": "时间序列基础模型",
        "concepts": [
            {"name": "时间序列", "terms": ["time series", "time-series"]},
            {"name": "基础模型", "terms": ["foundation model", "foundation models"]},
        ],
    },
    {
        "id": "molecule-diffusion",
        "query": "扩散模型用于分子生成",
        "concepts": [
            {"name": "分子生成", "terms": ["molecule generation", "molecular generation"]},
            {"name": "扩散模型", "terms": ["diffusion model", "diffusion models"]},
        ],
    },
    {
        "id": "causal-repr",
        "query": "因果推断结合表示学习",
        "concepts": [
            {"name": "因果推断", "terms": ["causal inference"]},
            {"name": "表示学习", "terms": ["representation learning"]},
        ],
    },
]


def _s2_query(query: str) -> str:
    """把 `"A" AND "B"` 转成 Semantic Scholar 的 `+"A" +"B"` 语法。"""
    parts = re.split(r"\s+AND\s+", query, flags=re.IGNORECASE)
    if len(parts) == 1:
        return query
    return " ".join(f"+{part.strip()}" for part in parts if part.strip())


def _strip_html(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text))).strip()


def _arxiv_html_date(block: str) -> date | None:
    match = re.search(r"Submitted</span>\s*(\d{1,2})\s+([A-Za-z]+),?\s*(\d{4})", block)
    if not match:
        return None
    try:
        return datetime.strptime(
            f"{match.group(1)} {match.group(2)} {match.group(3)}", "%d %B %Y"
        ).date()
    except ValueError:
        return None


async def search_arxiv_html(http: HttpClient, query: str, limit: int) -> list[Paper]:
    """arXiv 网页检索（无 API 配额限制），用于构建离线基准。"""
    text = await http.get_text(
        "https://arxiv.org/search/",
        params={
            "query": query,
            "searchtype": "all",
            "abstracts": "show",
            "order": "-announced_date_first",
            "size": min(max(limit, 25), 200),
        },
    )
    papers: list[Paper] = []
    for block in re.split(r'<li class="arxiv-result">', text)[1:]:
        uid_match = re.search(r"arxiv\.org/abs/([0-9.]+)", block)
        title_match = re.search(r'<p class="title is-5 mathjax">(.*?)</p>', block, re.S)
        abstract_match = re.search(
            r'<span class="abstract-full[^"]*"[^>]*>(.*?)</span>', block, re.S
        )
        if not (uid_match and title_match and abstract_match):
            continue
        abstract = re.sub(r"[△▽]\s*(Less|More)", " ", _strip_html(abstract_match.group(1)))
        papers.append(
            Paper(
                uid=f"arxiv:{uid_match.group(1)}",
                source="arxiv",
                title=_strip_html(title_match.group(1)),
                abstract=abstract.strip(),
                published=_arxiv_html_date(block),
                venue="arXiv",
            )
        )
        if len(papers) >= limit:
            break
    return papers


def concept_present(paper: Paper, concept: Concept) -> bool:
    title = (paper.title or "").lower()
    abstract = (paper.abstract or "").lower()
    return any(
        scoring._phrase_in(term.strip().lower(), title)
        or scoring._phrase_in(term.strip().lower(), abstract)
        for term in concept.terms
        if term.strip()
    )


def paper_row(paper: Paper, relevant: bool) -> dict:
    return {
        "uid": paper.uid,
        "title": paper.title,
        "abstract": paper.abstract,
        "published": paper.published.isoformat() if paper.published else None,
        "venue": paper.venue,
        "relevant": 1 if relevant else 0,
    }


async def build(args: argparse.Namespace) -> dict:
    queries: list[dict] = []
    async with HttpClient(timeout=60, retries=4) as http:
        for spec in QUERIES:
            concepts = [Concept(**item) for item in spec["concepts"]]
            pool: dict[str, Paper] = {}
            # 网页检索用“概念词空格拼接”的自由文本查询，结果里同时含交集论文和
            # 只命中一个概念的硬负例；API 源才需要布尔组合式
            combined = " AND ".join(f'"{concept.terms[0]}"' for concept in concepts)
            terms = [term for concept in concepts for term in concept.terms[:2]]
            if args.source == "arxiv_html":
                queries = [" ".join(concept.terms[0] for concept in concepts)]
            else:
                queries = [combined, *terms]
            queries = list(dict.fromkeys(queries))

            if args.source == "arxiv_html":
                for query in queries:
                    for paper in await search_arxiv_html(http, query, args.per_term):
                        if paper.published and paper.published < CUTOFF:
                            continue
                        pool.setdefault(paper.uid, paper)
                    await asyncio.sleep(args.sleep)
            elif args.source == "arxiv":
                for query in queries:
                    for paper in await search_arxiv(http, query, args.per_term, CUTOFF):
                        pool.setdefault(paper.uid, paper)
                    await asyncio.sleep(args.sleep)
            elif args.source == "semantic_scholar":
                for query in queries:
                    s2_query = _s2_query(query)
                    for paper in await search_semantic_scholar(
                        http, s2_query, args.per_term, CUTOFF, args.s2_api_key
                    ):
                        pool.setdefault(paper.uid, paper)
                    await asyncio.sleep(args.sleep)
            else:
                tasks = [
                    search_openalex(http, query, args.per_term, CUTOFF, args.mailto)
                    for query in queries
                ]
                for papers in await asyncio.gather(*tasks):
                    for paper in papers:
                        pool.setdefault(paper.uid, paper)

            relevant: list[dict] = []
            irrelevant: list[dict] = []
            for paper in pool.values():
                is_relevant = all(concept_present(paper, concept) for concept in concepts)
                (relevant if is_relevant else irrelevant).append(paper_row(paper, is_relevant))

            if len(relevant) < 2:
                print(f"跳过 {spec['id']}：交集合规论文只有 {len(relevant)} 篇")
                continue

            def sort_key(row: dict) -> str:
                return row["published"] or ""

            candidates = sorted(relevant, key=sort_key, reverse=True)[: args.relevant]
            candidates += sorted(irrelevant, key=sort_key, reverse=True)[: args.irrelevant]
            queries.append(
                {
                    "id": spec["id"],
                    "query": spec["query"],
                    "concepts": spec["concepts"],
                    "relevant_count": len(relevant),
                    "candidates": candidates,
                }
            )
            print(
                f"{spec['id']:<22} 候选 {len(candidates):>3} 篇（相关 {len(relevant)} 篇，"
                f"保留 {len(candidates) - min(len(relevant), args.relevant)} 篇负例）"
            )

    return {
        "built_at": date.today().isoformat(),
        "label_rule": "relevant = 每个概念至少一个英文同义词出现在标题或摘要中",
        "cutoff": CUTOFF.isoformat(),
        "queries": queries,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="构建站内多概念排序基准")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument(
        "--source",
        choices=("openalex", "arxiv_html", "arxiv", "semantic_scholar"),
        default="openalex",
    )
    parser.add_argument("--per-term", type=int, default=25, help="每个同义词检索多少篇")
    parser.add_argument("--sleep", type=float, default=3.0, help="请求间隔秒数")
    parser.add_argument("--s2-api-key", default="", help="Semantic Scholar API Key（可选）")
    parser.add_argument("--relevant", type=int, default=12, help="每条查询最多保留多少正例")
    parser.add_argument("--irrelevant", type=int, default=18, help="每条查询最多保留多少负例")
    parser.add_argument(
        "--mailto", default="", help="OpenAlex 礼貌池邮箱（可选，提高配额）"
    )
    return parser.parse_args(argv)


async def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    result = await build(args)
    if not result["queries"]:
        raise SystemExit("没有构建出任何查询，请检查网络或概念词")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    total = sum(len(item["candidates"]) for item in result["queries"])
    print(f"\n已写入 {args.out}：{len(result['queries'])} 条查询 / {total} 篇候选论文")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
