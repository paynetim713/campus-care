"""混合 RAG 检索引擎：Markdown 结构化切片 + FAISS 向量检索 + BM25 全文检索 + RRF 融合 + Cross-Encoder 重排 + 阈值过滤。
"""
from __future__ import annotations

import hashlib
import math
import os
import re
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import faiss
import jieba
import numpy as np
from dotenv import load_dotenv
from rank_bm25 import BM25Okapi

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

CACHE_ROOT = ROOT / ".cache"
UPLOADS_DIR = ROOT / "data" / "kb_uploads"
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
os.environ.setdefault("HF_HOME", str(CACHE_ROOT / "hf"))
os.environ.setdefault("FASTEMBED_CACHE_PATH", str(CACHE_ROOT / "fastembed"))

jieba.setLogLevel(20)

STOPWORDS = {
    "的", "了", "吗", "呢", "啊", "吧", "呀", "是", "在", "和", "与", "或",
    "有", "我", "你", "他", "她", "它", "这", "那", "个", "种", "请问", "一下",
    "可以", "怎么", "如何", "什么", "哪里", "哪些", "是否", "能不能", "需要",
}
BGE_QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："


@dataclass
class Chunk:
    chunk_id: str
    doc_file: str
    doc_title: str
    section: str
    source: str
    text: str
    origin: str = "builtin"


@dataclass
class _Corpus:
    chunks: list[Chunk]
    tokenized: list[list[str]]
    bm25: BM25Okapi
    index: Any


def tokenize_zh(text: str) -> list[str]:
    tokens = []
    for tok in jieba.lcut_for_search(text.lower()):
        t = tok.strip()
        if not t or re.fullmatch(r"[\W_]+", t) or t in STOPWORDS:
            continue
        tokens.append(t)
    return tokens or list(text.lower())


def chunk_markdown_file(md_path: Path | str, max_chars: int = 380, overlap: int = 60,
                        id_prefix: str = "", origin: str = "builtin") -> list[Chunk]:
    """按 ## 标题切分章节；超长章节再做重叠滑窗；每块头部拼上「文档标题 - 章节名」。"""
    md_path = Path(md_path)
    raw = md_path.read_text(encoding="utf-8").strip()
    if not raw:
        return []
    lines = raw.splitlines()
    doc_title, body_lines = md_path.stem, lines
    if lines and lines[0].startswith("# "):
        doc_title, body_lines = lines[0][2:].strip(), lines[1:]

    sections: list[tuple[str, str]] = []
    current_sec, buf = doc_title, []
    for line in body_lines:
        if line.startswith("## "):
            if buf:
                sections.append((current_sec, "\n".join(buf).strip()))
            current_sec, buf = line[3:].strip(), []
        else:
            buf.append(line)
    if buf:
        sections.append((current_sec, "\n".join(buf).strip()))

    chunks: list[Chunk] = []
    sec_idx = 0
    for sec_title, body in sections:
        body = body.strip()
        if not body:
            continue
        if len(body) <= max_chars:
            pieces = [body]
        else:
            pieces, start = [], 0
            while start < len(body):
                end = min(len(body), start + max_chars)
                pieces.append(body[start:end].strip())
                if end == len(body):
                    break
                start = end - overlap
        for sub_i, piece in enumerate(pieces):
            base_id = f"{id_prefix}{md_path.stem}#{sec_idx}"
            chunks.append(
                Chunk(
                    chunk_id=base_id if len(pieces) == 1 else f"{base_id}.{sub_i}",
                    doc_file=md_path.name,
                    doc_title=doc_title,
                    section=sec_title,
                    source=f"{md_path.name} · {sec_title}",
                    text=f"【{doc_title} - {sec_title}】\n{piece}",
                    origin=origin,
                )
            )
        sec_idx += 1
    return chunks


def load_and_chunk_docs(docs_dir: Path | None = None, max_chars: int = 380, overlap: int = 60,
                        extra_dirs: list[Path] | None = None) -> list[Chunk]:
    folder = Path(docs_dir) if docs_dir else ROOT / "docs"
    chunks: list[Chunk] = []
    for md_path in sorted(folder.glob("*.md")):
        chunks.extend(chunk_markdown_file(md_path, max_chars, overlap))
    for extra in extra_dirs or []:
        extra = Path(extra)
        if extra.exists():
            for md_path in sorted(extra.glob("*.md")):
                chunks.extend(chunk_markdown_file(md_path, max_chars, overlap, id_prefix="up_", origin="upload"))
    return chunks


def _sigmoid(x: float) -> float:
    try:
        return 1.0 / (1.0 + math.exp(-float(x)))
    except OverflowError:
        return 0.0 if x < 0 else 1.0


class HybridRAG:
    """支持 keyword / bm25 / vector / hybrid / hybrid_rerank 五种模式（方便做消融评测）。"""

    def __init__(
        self,
        docs_dir: Path | None = None,
        uploads_dir: Path | None = None,
        include_uploads: bool = True,
        embed_model_name: str = "BAAI/bge-small-zh-v1.5",
        rerank_model_name: str = "BAAI/bge-reranker-base",
        # 经 60 组评测的正负样本分数分布标定：0.20 不误伤口语正样本（最低 0.219），能拦截明显题外问题（≤0.11）；
        # 含干扰词的擦边问题由生成层依据“资料未收录即拒答”做二次判断。
        rerank_threshold: float = 0.20,
        enable_reranker: bool = True,
    ) -> None:
        self.docs_dir = Path(docs_dir) if docs_dir else ROOT / "docs"
        self.uploads_dir = Path(uploads_dir) if uploads_dir else UPLOADS_DIR
        self.include_uploads = include_uploads
        self.embed_model_name = embed_model_name
        self.rerank_model_name = rerank_model_name
        self.rerank_threshold = rerank_threshold
        self._write_lock = threading.Lock()

        from fastembed import TextEmbedding

        self._cache_dir = os.getenv("FASTEMBED_CACHE_PATH") or str(CACHE_ROOT / "fastembed")
        Path(self._cache_dir).mkdir(parents=True, exist_ok=True)
        self._embedder = TextEmbedding(model_name=self.embed_model_name, cache_dir=self._cache_dir)

        extra = [self.uploads_dir] if self.include_uploads else []
        self._corpus = self._build_corpus(load_and_chunk_docs(self.docs_dir, extra_dirs=extra))

        self._reranker = None
        if enable_reranker:
            from fastembed.rerank.cross_encoder import TextCrossEncoder

            self._reranker = TextCrossEncoder(model_name=self.rerank_model_name, cache_dir=self._cache_dir)

    # ---------------- 索引构建 ----------------
    @property
    def chunks(self) -> list[Chunk]:
        return self._corpus.chunks

    @property
    def chunk_by_id(self) -> dict[str, Chunk]:
        return {c.chunk_id: c for c in self._corpus.chunks}

    def _embed(self, texts: list[str]) -> np.ndarray:
        vectors = np.array(list(self._embedder.embed(texts)), dtype=np.float32)
        faiss.normalize_L2(vectors)
        return vectors

    def _fingerprint(self, chunks: list[Chunk]) -> str:
        h = hashlib.sha256(self.embed_model_name.encode())
        for c in chunks:
            h.update(c.chunk_id.encode())
            h.update(c.text.encode())
        return h.hexdigest()[:16]

    def _load_or_build_faiss(self, chunks: list[Chunk], base_index: Any = None, base_count: int = 0) -> Any:
        idx_dir = CACHE_ROOT / "faiss"
        idx_dir.mkdir(parents=True, exist_ok=True)
        idx_file = idx_dir / f"campuscare_{self._fingerprint(chunks)}.faiss"
        if idx_file.exists():
            # faiss.write_index/read_index 在 Windows 中文路径下会失败，统一用字节流序列化
            return faiss.deserialize_index(np.frombuffer(idx_file.read_bytes(), dtype=np.uint8))

        if base_index is not None and 0 < base_count <= len(chunks):
            index = faiss.clone_index(base_index)
            new_chunks = chunks[base_count:]
            if new_chunks:
                index.add(self._embed([c.text for c in new_chunks]))
        else:
            vectors = self._embed([c.text for c in chunks])
            index = faiss.IndexFlatIP(vectors.shape[1])
            index.add(vectors)
        idx_file.write_bytes(faiss.serialize_index(index).tobytes())
        return index

    def _build_corpus(self, chunks: list[Chunk], base_index: Any = None, base_count: int = 0) -> _Corpus:
        if not chunks:
            raise ValueError("知识库为空，docs/ 目录下至少需要一份 Markdown 文档")
        tokenized = [tokenize_zh(c.text) for c in chunks]
        return _Corpus(
            chunks=chunks,
            tokenized=tokenized,
            bm25=BM25Okapi(tokenized),
            index=self._load_or_build_faiss(chunks, base_index, base_count),
        )

    def upsert_document(self, md_path: Path) -> dict[str, Any]:
        """把上传的文档写入索引：新文档增量追加，同名文档全量重建。"""
        t0 = time.perf_counter()
        md_path = Path(md_path)
        with self._write_lock:
            old = self._corpus
            new_chunks = chunk_markdown_file(md_path, id_prefix="up_", origin="upload")
            if not new_chunks:
                raise ValueError("文档内容为空")
            stem_prefix = f"up_{md_path.stem}#"
            if any(c.chunk_id.startswith(stem_prefix) for c in old.chunks):
                chunks = [c for c in old.chunks if not c.chunk_id.startswith(stem_prefix)] + new_chunks
                corpus, mode = self._build_corpus(chunks), "replace"
            else:
                chunks = old.chunks + new_chunks
                corpus, mode = self._build_corpus(chunks, base_index=old.index, base_count=len(old.chunks)), "incremental"
            self._corpus = corpus
        return {
            "doc": md_path.name,
            "mode": mode,
            "chunks_added": len(new_chunks),
            "total_chunks": len(corpus.chunks),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    def list_documents(self) -> list[dict[str, Any]]:
        docs: dict[tuple[str, str], dict[str, Any]] = {}
        for c in self._corpus.chunks:
            item = docs.setdefault((c.origin, c.doc_file), {
                "doc_file": c.doc_file, "doc_title": c.doc_title, "origin": c.origin, "chunks": 0})
            item["chunks"] += 1
        return list(docs.values())

    # ---------------- 检索 ----------------
    @staticmethod
    def _search_keyword_baseline(corp: _Corpus, query: str, top_k: int) -> list[tuple[int, float]]:
        """V1 基线：字面词重叠匹配（用于评测对比）。"""
        q_tokens = set(tokenize_zh(query))
        scored = []
        for idx, doc_toks in enumerate(corp.tokenized):
            overlap = len(q_tokens & set(doc_toks))
            if overlap > 0:
                scored.append((idx, float(overlap) / max(1, len(q_tokens))))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:top_k]

    @staticmethod
    def _search_bm25(corp: _Corpus, query: str, top_k: int) -> list[tuple[int, float]]:
        scores = corp.bm25.get_scores(tokenize_zh(query))
        order = np.argsort(scores)[::-1][:top_k]
        return [(int(i), float(scores[i])) for i in order if scores[i] > 0]

    def _search_vector(self, corp: _Corpus, query: str, top_k: int) -> list[tuple[int, float]]:
        q_vec = self._embed([BGE_QUERY_PREFIX + query])
        sims, ids = corp.index.search(q_vec, min(top_k, len(corp.chunks)))
        return [(int(i), float(s)) for i, s in zip(ids[0], sims[0]) if i >= 0]

    @staticmethod
    def _rrf_fuse(vec_hits: list[tuple[int, float]], bm25_hits: list[tuple[int, float]],
                  k: int = 60) -> list[tuple[int, float]]:
        scores: dict[int, float] = {}
        for rank, (idx, _) in enumerate(vec_hits, start=1):
            scores[idx] = scores.get(idx, 0.0) + 1.0 / (k + rank)
        for rank, (idx, _) in enumerate(bm25_hits, start=1):
            scores[idx] = scores.get(idx, 0.0) + 1.0 / (k + rank)
        return sorted(scores.items(), key=lambda x: x[1], reverse=True)

    def search(self, query: str, top_k: int = 3, mode: str = "hybrid_rerank",
               apply_threshold: bool = True) -> dict[str, Any]:
        corp = self._corpus  # 取当前快照，检索过程中不受热更新影响
        q = query.strip()
        if not q:
            return {"hits": [], "below_threshold": True, "mode": mode, "top_score": 0.0}

        if mode in ("keyword", "bm25"):
            raw = self._search_keyword_baseline(corp, q, top_k) if mode == "keyword" else self._search_bm25(corp, q, top_k)
            hits = self._format_hits(corp, raw, score_type=mode)
            return {"hits": hits, "below_threshold": not hits, "mode": mode,
                    "top_score": hits[0]["score"] if hits else 0.0}

        if mode == "vector":
            hits = self._format_hits(corp, self._search_vector(corp, q, top_k), score_type="cosine")
            below = apply_threshold and (not hits or hits[0]["score"] < 0.42)
            return {"hits": [] if below else hits, "below_threshold": below, "mode": mode,
                    "top_score": hits[0]["score"] if hits else 0.0}

        recall_k = min(12, len(corp.chunks))
        vec_hits = self._search_vector(corp, q, recall_k)
        bm25_hits = self._search_bm25(corp, q, recall_k)
        fused = self._rrf_fuse(vec_hits, bm25_hits, k=60)
        vec_rank = {idx: r for r, (idx, _) in enumerate(vec_hits, start=1)}
        bm_rank = {idx: r for r, (idx, _) in enumerate(bm25_hits, start=1)}
        debug = {idx: {"vector_rank": vec_rank.get(idx), "bm25_rank": bm_rank.get(idx), "rrf": round(sc, 4)}
                 for idx, sc in fused}

        if mode == "hybrid" or not self._reranker:
            hits = self._format_hits(corp, fused[:top_k], score_type="rrf", debug=debug)
            return {"hits": hits, "below_threshold": not hits, "mode": "hybrid",
                    "top_score": hits[0]["score"] if hits else 0.0}

        candidates = [idx for idx, _ in fused[: min(10, len(fused))]]
        logits = list(self._reranker.rerank(q, [corp.chunks[i].text for i in candidates]))
        reranked = sorted(((i, _sigmoid(s)) for i, s in zip(candidates, logits)), key=lambda x: x[1], reverse=True)
        top_score = reranked[0][1] if reranked else 0.0
        if apply_threshold and top_score < self.rerank_threshold:
            return {"hits": [], "below_threshold": True, "mode": "hybrid_rerank", "top_score": round(top_score, 4)}

        kept = [item for item in reranked[:top_k] if item[1] >= self.rerank_threshold * 0.7] or reranked[:1]
        return {
            "hits": self._format_hits(corp, kept, score_type="rerank_prob", debug=debug),
            "below_threshold": False,
            "mode": "hybrid_rerank",
            "top_score": round(top_score, 4),
        }

    @staticmethod
    def _format_hits(corp: _Corpus, pairs: list[tuple[int, float]], score_type: str,
                     debug: dict[int, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        results = []
        for idx, sc in pairs:
            d = asdict(corp.chunks[idx])
            d["score"] = round(float(sc), 4)
            d["score_type"] = score_type
            if debug and idx in debug:
                d.update(debug[idx])
            results.append(d)
        return results


_RAG_SINGLETON: HybridRAG | None = None


def get_rag() -> HybridRAG:
    global _RAG_SINGLETON
    if _RAG_SINGLETON is None:
        _RAG_SINGLETON = HybridRAG()
    return _RAG_SINGLETON
