# campus-care-agent

CampusCare 的报修客服服务，用 FastAPI + LangGraph 写的，接 DeepSeek 做多步工具调用，本地跑 `bge-small-zh-v1.5`（FAISS）+ BM25 + `bge-reranker-base` 做制度文档检索。

默认用本地 SQLite 跑自带的测试工单；在 `.env` 里配好 `CAMPUSCARE_TOKEN` 和 `CAMPUSCARE_PORT` 就可以直接连同仓库的 Spring Boot 后端。

## 主要功能

- **查工单**：按工单号或设备关键词查本人名下工单和状态，他人工单与不存在的单号返回一致提示，防止枚举。
- **制度问答**：7 份报修规章按二级标题切分，向量 + BM25（RRF）召回后再重排，低于阈值（0.20）直接拒答，回答带来源编号。
- **写操作二次确认**：新建报修、评价已完成工单、撤销新建工单先生成待确认卡片，用户点确认后经后端复验再写库，不让模型静默改数据。
- **知识库热更新**：页面右上角可直接上传新的 Markdown 通知，增量写入索引并清掉旧 FAQ 缓存，不用重启。
- **运行保护与观测**：SSE 流式输出（支持中断）、滑动窗口限流（可选 Redis，默认内存）、每日 Token 预算上限自动降级本地规则、SQLite 记录 Trace 耗时和 Token（`/metrics`）。

## 运行

需要 Python 3.11+。

```bash
cd campus-care-agent
cp .env.example .env    # 填 DEEPSEEK_API_KEY（不填也会自动走本地检索 + 规则降级）
pip install -r requirements.txt
python app.py --open
```

默认打开 `http://127.0.0.1:8008/`（8008 被占用会自动顺延）。

Docker 运行：

```bash
docker build -t campuscare-agent .
docker run -p 7860:7860 --env-file .env campuscare-agent
```

## 测试与评测

```bash
pytest test_v2.py -v    # 离线单测，不消耗 API
python eval.py          # 跑 60 组 RAG 消融与 Agent 端到端评测
```

最近一次 60 组离线评测（24 个文档块，36 条制度检索 + 8 条题外拒答 + 16 条多步与安全用例）：

| 检索方式 | Recall@1 | Recall@3 | MRR@3 | 题外拒答 | 平均耗时 |
|---|---:|---:|---:|---:|---:|
| 关键词基线 | 83.3% | 94.4% | 0.880 | 25.0% | 0.1 ms |
| BM25 | 80.6% | 91.7% | 0.852 | 25.0% | 0.3 ms |
| FAISS 向量 | 86.1% | 97.2% | 0.912 | 37.5% | 3.3 ms |
| 混合 RRF | 86.1% | 91.7% | 0.889 | 0.0% | 3.0 ms |
| 混合 + Rerank + 阈值 | 97.2% | 97.2% | 0.972 | 75.0% | 587.7 ms |

16 组多步查单、两阶段写确认及安全用例工具命中 16/16，回答校验通过 16/16。
