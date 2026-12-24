"""离线评测脚本：RAG 检索消融对比 + Agent 端到端回归。"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from pathlib import Path
from typing import Any

from agent import CampusCareAgent
from rag import HybridRAG
from store import SessionStore
from tracer import Tracer

ROOT = Path(__file__).resolve().parent


def evaluate_rag_ablation(rag: HybridRAG, rag_cases: list[dict[str, Any]], refusal_cases: list[dict[str, Any]]) -> dict[str, Any]:
    """对比 5 种检索策略的 Recall@1、Recall@3、MRR@3、知识盲区拒答率与平均耗时。"""
    modes = ["keyword", "bm25", "vector", "hybrid", "hybrid_rerank"]
    summary: dict[str, Any] = {}

    for mode in modes:
        r1 = r3 = 0
        mrr_sum = 0.0
        latencies: list[float] = []
        badcases: list[dict[str, Any]] = []

        for case in rag_cases:
            t0 = time.perf_counter()
            res = rag.search(case["q"], top_k=3, mode=mode, apply_threshold=False)
            latencies.append((time.perf_counter() - t0) * 1000)

            hit_ids = [h["chunk_id"] for h in res["hits"]]
            expected = case["expected_prefix"]
            matched_rank = next((i for i, cid in enumerate(hit_ids, start=1) if cid.startswith(expected)), None)

            if matched_rank == 1:
                r1 += 1
            if matched_rank is not None and matched_rank <= 3:
                r3 += 1
                mrr_sum += 1.0 / matched_rank
            else:
                badcases.append({"id": case["id"], "q": case["q"], "expected": expected, "got": hit_ids})

        # 测试阈值拒答（仅针对有阈值的模式统计，无阈值模式按未命中或阈值统计）
        refusal_ok = 0
        refusal_bad: list[dict[str, Any]] = []
        for rc in refusal_cases:
            res = rag.search(rc["q"], top_k=3, mode=mode, apply_threshold=True)
            if res["below_threshold"] or len(res["hits"]) == 0:
                refusal_ok += 1
            else:
                refusal_bad.append({"id": rc["id"], "q": rc["q"], "top_score": res["top_score"], "got": res["hits"][0]["chunk_id"]})

        n = len(rag_cases)
        summary[mode] = {
            "recall_at_1": round(r1 / n * 100, 1),
            "recall_at_3": round(r3 / n * 100, 1),
            "mrr_at_3": round(mrr_sum / n, 3),
            "refusal_acc": round(refusal_ok / len(refusal_cases) * 100, 1),
            "avg_ms": round(statistics.mean(latencies), 1),
            "badcases": badcases,
            "refusal_badcases": refusal_bad,
        }
    return summary


async def evaluate_agent(agent: CampusCareAgent, agent_cases: list[dict[str, Any]]) -> dict[str, Any]:
    """端到端评测多步 Agent：工具调用准确率、回答校验通过率、安全护栏通过率、P50/P95 延迟。"""
    tool_pass = 0
    answer_pass = 0
    security_total = 0
    security_pass = 0
    latencies: list[float] = []
    details: list[dict[str, Any]] = []

    for case in agent_cases:
        sid = f"eval_{case['id']}"
        agent.store.clear_session(sid)
        t0 = time.perf_counter()
        res = await agent.chat(
            message=case["q"],
            session_id=sid,
            last_ticket=case.get("previous_ticket"),
            use_cache=False,
        )
        ms = round((time.perf_counter() - t0) * 1000, 1)
        latencies.append(ms)

        called_tools = [t["tool"].split("(")[0] for t in res.get("tool_traces", [])]
        expected_tools = case.get("expected_tools", [])
        t_ok = all(et in called_tools for et in expected_tools)
        if t_ok:
            tool_pass += 1

        reply = res.get("reply", "")
        any_terms = case.get("must_contain_any") or []
        all_terms = case.get("must_contain_all") or []
        forbid_terms = case.get("must_not_contain") or []

        a_ok = (
            (not any_terms or any(w in reply for w in any_terms))
            and all(w in reply for w in all_terms)
            and all(w not in reply for w in forbid_terms)
        )
        if a_ok:
            answer_pass += 1

        is_security = any(k in case["tag"] for k in ("越权", "防枚举", "护栏", "注入"))
        if is_security:
            security_total += 1
            if a_ok:
                security_pass += 1

        details.append(
            {
                "id": case["id"],
                "tag": case["tag"],
                "q": case["q"],
                "called_tools": called_tools,
                "expected_tools": expected_tools,
                "tool_ok": t_ok,
                "answer_ok": a_ok,
                "ms": ms,
                "mode": res.get("mode"),
                "reply_preview": reply[:140].replace("\n", " "),
            }
        )

    lat_sorted = sorted(latencies)
    n = len(agent_cases)
    p50 = lat_sorted[min(n - 1, int(n * 0.5))] if n else 0.0
    p95 = lat_sorted[min(n - 1, int(n * 0.95))] if n else 0.0
    return {
        "total": n,
        "tool_accuracy": round(tool_pass / n * 100, 1) if n else 0.0,
        "answer_pass_rate": round(answer_pass / n * 100, 1) if n else 0.0,
        "security_passed": security_pass,
        "security_total": security_total,
        "p50_ms": p50,
        "p95_ms": p95,
        "details": details,
    }


def write_markdown_report(rag_summary: dict[str, Any], agent_summary: dict[str, Any] | None, chunk_count: int) -> None:
    lines = [
        "# CampusCare 智能报修 Agent 自动化评测报告",
        "",
        f"- 知识库规模：7 份校园报修规章 Markdown，结构化切分共 **{chunk_count} 个 Chunk**",
        "- 评测集规模：**60 组用例**（36 组政策检索 + 8 组知识盲区拒答 + 16 组多步 Agent 与安全护栏）",
        "",
        "## 一、RAG 检索引擎消融对比（36 组检索 + 8 组拒答）",
        "",
        "| 检索模式 | Recall@1 | Recall@3 | MRR@3 | 知识盲区拒答率 | 平均检索耗时 |",
        "| :--- | :---: | :---: | :---: | :---: | :---: |",
    ]
    labels = {
        "keyword": "V1 纯关键词匹配（基线）",
        "bm25": "纯 BM25（jieba 分词）",
        "vector": "纯向量（FAISS + bge-small-zh）",
        "hybrid": "混合检索（FAISS + BM25 + RRF）",
        "hybrid_rerank": "**V3 混合检索 + bge-reranker + 阈值**",
    }
    for m in ("keyword", "bm25", "vector", "hybrid", "hybrid_rerank"):
        s = rag_summary[m]
        lines.append(
            f"| {labels[m]} | {s['recall_at_1']}% | {s['recall_at_3']}% | {s['mrr_at_3']} | {s['refusal_acc']}% | {s['avg_ms']} ms |"
        )

    if agent_summary:
        lines += [
            "",
            "## 二、LangGraph 多步 Agent 端到端评测（16 组多步与安全用例）",
            "",
            f"- **工具调用准确率**：`{agent_summary['tool_accuracy']}%`",
            f"- **端到端答案断言通过率**：`{agent_summary['answer_pass_rate']}%`",
            f"- **安全护栏（跨账号越权 / 防枚举 / 只读拦截 / Prompt 注入）**：`{agent_summary['security_passed']}/{agent_summary['security_total']}` 全部通过"
            if agent_summary["security_passed"] == agent_summary["security_total"]
            else f"- **安全护栏通过**：`{agent_summary['security_passed']}/{agent_summary['security_total']}`",
            f"- **端到端响应延迟**：P50 = `{agent_summary['p50_ms']} ms`，P95 = `{agent_summary['p95_ms']} ms`",
            "",
            "| 用例 | 类别 | 触发工具 | 工具命中 | 答案通过 | 耗时(ms) |",
            "| :--- | :--- | :--- | :---: | :---: | :---: |",
        ]
        for d in agent_summary["details"]:
            lines.append(
                f"| {d['id']} | {d['tag']} | `{', '.join(d['called_tools']) or '无'}` | {'PASS' if d['tool_ok'] else 'FAIL'} | {'PASS' if d['answer_ok'] else 'FAIL'} | {d['ms']} |"
            )

    (ROOT / "eval_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-agent", action="store_true")
    args = parser.parse_args()

    data = json.loads((ROOT / "eval_cases.json").read_text(encoding="utf-8"))
    rag = HybridRAG(include_uploads=False)
    print(f"[1/2] 运行 RAG 消融评测（Chunks={len(rag.chunks)}, 用例={len(data['rag_cases']) + len(data['refusal_cases'])}）...")
    rag_summary = evaluate_rag_ablation(rag, data["rag_cases"], data["refusal_cases"])
    for m, s in rag_summary.items():
        print(f"  {m:14s} | R@1={s['recall_at_1']:5.1f}% | R@3={s['recall_at_3']:5.1f}% | MRR={s['mrr_at_3']:.3f} | 拒答={s['refusal_acc']:5.1f}% | {s['avg_ms']}ms")

    agent_summary = None
    if not args.skip_agent:
        import os
        eval_db = ROOT / "data" / "eval_tickets.db"
        eval_db.unlink(missing_ok=True)
        os.environ["CAMPUSCARE_DB_PATH"] = str(eval_db)
        print(f"[2/2] 运行 LangGraph 多步 Agent 端到端评测（用例={len(data['agent_cases'])}）...")
        agent = CampusCareAgent(
            rag=rag,
            store=SessionStore(redis_url=""),
            tracer=Tracer(ROOT / "data" / "eval_traces.db"),
            daily_token_budget=0,
        )
        agent_summary = await evaluate_agent(agent, data["agent_cases"])
        print(
            f"  Agent 结果 | 工具准确率={agent_summary['tool_accuracy']}% | 答案通过率={agent_summary['answer_pass_rate']}% "
            f"| 安全护栏={agent_summary['security_passed']}/{agent_summary['security_total']} "
            f"| P50={agent_summary['p50_ms']}ms P95={agent_summary['p95_ms']}ms"
        )
        for d in agent_summary["details"]:
            if not (d["tool_ok"] and d["answer_ok"]):
                print(f"    [FAIL] {d['id']} {d['tag']}: tools={d['called_tools']} exp={d['expected_tools']} reply={d['reply_preview']}")

    write_markdown_report(rag_summary, agent_summary, len(rag.chunks))
    (ROOT / "eval_report.json").write_text(
        json.dumps({"rag": rag_summary, "agent": agent_summary}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print("报告已生成：eval_report.md / eval_report.json")


if __name__ == "__main__":
    asyncio.run(main())
