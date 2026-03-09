"""하이브리드 검색 모듈 (Chroma + BM25 + RRF)"""
import json
import logging
import pickle
import re
from pathlib import Path

import torch
import chromadb
import numpy as np
from sentence_transformers import SentenceTransformer

from src.config import SYNONYMS_PATH

logger = logging.getLogger(__name__)


def _load_synonyms() -> dict[str, list[str]]:
    """동의어 사전 로드. 파일이 없으면 빈 사전 반환."""
    if SYNONYMS_PATH.exists():
        with open(SYNONYMS_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {}


_QUERY_SYNONYMS: dict[str, list[str]] = _load_synonyms()


def expand_query(query: str) -> str:
    """쿼리에 한영 동의어를 추가하여 확장.

    원본 쿼리를 유지하고 매칭된 동의어를 뒤에 덧붙임.
    BM25 검색의 키워드 커버리지를 넓히기 위한 용도.
    """
    additions: list[str] = []
    query_lower = query.lower()

    for term, synonyms in _QUERY_SYNONYMS.items():
        if term.lower() in query_lower or term in query:
            for syn in synonyms:
                if syn.lower() not in query_lower:
                    additions.append(syn)

    if additions:
        expanded = f"{query} {' '.join(additions)}"
        logger.info("쿼리 확장: '%s' → '%s'", query[:50], expanded[:100])
        return expanded
    return query


def tokenize_for_bm25(text: str) -> list[str]:
    """BM25용 토크나이저.

    한국어: 2~4글자 n-gram + 공백 기반 단어
    영어: 소문자 변환 + 공백 분리
    특수문자 제거
    """
    cleaned = re.sub(r"[^\w\s가-힣]", " ", text)
    words = cleaned.split()

    tokens = []
    for word in words:
        if re.search(r"[가-힣]", word):
            tokens.append(word)
            korean_chars = re.findall(r"[가-힣]+", word)
            for segment in korean_chars:
                for n in range(2, 5):
                    for i in range(len(segment) - n + 1):
                        tokens.append(segment[i : i + n])
        else:
            tokens.append(word.lower())

    return tokens


class Retriever:
    def __init__(self, embedding_model: str, chroma_dir: Path, bm25_path: Path):
        """
        embedding_model: HuggingFace 모델명 (예: "dragonkue/BGE-m3-ko")
        chroma_dir: Chroma 저장 경로
        bm25_path: BM25 인덱스 경로 (.pkl)
        """
        logger.info("임베딩 모델 로딩: %s", embedding_model)
        device = "cuda" if torch.cuda.is_available() else "cpu"
        self.model = SentenceTransformer(embedding_model, device=device, model_kwargs={"torch_dtype": torch.float16})
        logger.info("임베딩 디바이스: %s", device)
        logger.info("임베딩 모델 로딩 완료")

        logger.info("Chroma 컬렉션 로딩: %s", chroma_dir)
        client = chromadb.PersistentClient(path=str(chroma_dir))
        self.collection = client.get_collection("documents")
        logger.info("Chroma 컬렉션 로딩 완료 (%d 청크)", self.collection.count())

        logger.info("BM25 인덱스 로딩: %s", bm25_path)
        with open(bm25_path, "rb") as f:
            bm25_data = pickle.load(f)
        self.bm25 = bm25_data["bm25"]
        self.bm25_texts = bm25_data["texts"]
        self.bm25_chunks = bm25_data["chunks"]
        logger.info("BM25 인덱스 로딩 완료 (%d 청크)", len(self.bm25_texts))

        # 인접 청크 검색을 위한 doc_id+chunk_index → BM25 인덱스 매핑
        # 전제: Chroma와 BM25의 청크 집합이 동일 (indexer.build()에서 동일 chunks 사용)
        self._chunk_lookup: dict[str, int] = {}
        for i, chunk in enumerate(self.bm25_chunks):
            meta = chunk.get("metadata", {})
            key = f"{meta.get('doc_id', '')}_{meta.get('chunk_index', '')}"
            self._chunk_lookup[key] = i

    def search(
        self, query: str, top_k: int = 20, context_window: int = 1
    ) -> list[dict]:
        """하이브리드 검색: vector + BM25 → RRF 병합 → 인접 청크 확장 → 상위 top_k개.

        context_window: 매칭된 청크의 전후로 포함할 인접 청크 수 (기본 1).
            0이면 인접 청크 미포함 (기존 동작).
        """
        logger.info("검색 쿼리: %s (top_k=%d, context_window=%d)", query, top_k, context_window)

        # 쿼리 확장 (BM25용)
        expanded_query = expand_query(query)

        vector_results = self._vector_search(query, top_k)
        bm25_results = self._bm25_search(expanded_query, top_k)
        merged = self._rrf_merge(vector_results, bm25_results)

        # 인접 청크 확장
        if context_window > 0:
            merged = self._expand_context(merged, top_k, context_window)

        logger.info(
            "검색 완료: %d 결과 (RRF 병합 + 인접 확장 후 상위 %d)",
            len(merged[:top_k]), top_k,
        )
        return merged[:top_k]

    def _vector_search(self, query: str, top_k: int) -> list[dict]:
        """Chroma 벡터 검색."""
        embedding = self.model.encode([query]).tolist()
        results = self.collection.query(
            query_embeddings=embedding, n_results=top_k
        )

        output = []
        for i in range(len(results["ids"][0])):
            output.append({
                "text": results["documents"][0][i],
                "metadata": results["metadatas"][0][i],
                "score": 1 - results["distances"][0][i],
            })
        return output

    def _bm25_search(self, query: str, top_k: int) -> list[dict]:
        """BM25 키워드 검색."""
        tokenized_query = tokenize_for_bm25(query)
        scores = self.bm25.get_scores(tokenized_query)
        top_indices = np.argsort(scores)[::-1][:top_k]

        output = []
        for idx in top_indices:
            if scores[idx] > 0:
                output.append({
                    "text": self.bm25_chunks[idx]["text"],
                    "metadata": self.bm25_chunks[idx]["metadata"],
                    "score": float(scores[idx]),
                })
        return output

    def _rrf_merge(
        self,
        vector_results: list[dict],
        bm25_results: list[dict],
        k: int = 60,
    ) -> list[dict]:
        """Reciprocal Rank Fusion으로 두 결과 병합.

        preamble(문서 첫 청크) 또는 chunk_index==0인 청크에 소량의 가산점 부여.
        """
        merged: dict[str, dict] = {}
        preamble_boost = 0.003  # 약한 부스트 (~RRF rank 5 차이 수준)

        def _chunk_key(metadata: dict) -> str:
            return f"{metadata.get('doc_id', '')}_{metadata.get('chunk_index', '')}"

        for rank, item in enumerate(vector_results):
            key = _chunk_key(item["metadata"])
            if key not in merged:
                merged[key] = {
                    "text": item["text"],
                    "metadata": item["metadata"],
                    "score": 0.0,
                    "sources": [],
                }
            merged[key]["score"] += 1 / (k + rank + 1)
            if "vector" not in merged[key]["sources"]:
                merged[key]["sources"].append("vector")

        for rank, item in enumerate(bm25_results):
            key = _chunk_key(item["metadata"])
            if key not in merged:
                merged[key] = {
                    "text": item["text"],
                    "metadata": item["metadata"],
                    "score": 0.0,
                    "sources": [],
                }
            merged[key]["score"] += 1 / (k + rank + 1)
            if "bm25" not in merged[key]["sources"]:
                merged[key]["sources"].append("bm25")

        # sources에 vector와 bm25 둘 다 있으면 "both"로 표시
        # preamble 부스팅: 문서의 첫 청크(목차/개요)에 가산점
        for item in merged.values():
            if "vector" in item["sources"] and "bm25" in item["sources"]:
                item["sources"] = ["both"]
            meta = item["metadata"]
            section = str(meta.get("section", ""))
            chunk_idx = meta.get("chunk_index", -1)
            if chunk_idx == 0 or section.lower() == "preamble":
                item["score"] += preamble_boost

        # 점수 내림차순 정렬
        sorted_results = sorted(merged.values(), key=lambda x: x["score"], reverse=True)
        return sorted_results

    def _expand_context(
        self, results: list[dict], top_k: int, window: int = 1
    ) -> list[dict]:
        """검색 결과의 인접 청크(전후 window개)를 추가.

        이미 결과에 포함된 청크는 중복 추가하지 않음.
        인접 청크는 원본 청크보다 낮은 점수를 받아 정렬 시 뒤에 배치됨.
        """
        existing_keys: set[str] = set()
        for item in results:
            meta = item["metadata"]
            existing_keys.add(f"{meta.get('doc_id', '')}_{meta.get('chunk_index', '')}")

        adjacent: list[dict] = []
        for item in results[:top_k]:
            meta = item["metadata"]
            doc_id = meta.get("doc_id", "")
            chunk_idx = meta.get("chunk_index", -1)
            if chunk_idx < 0:
                continue

            # 전후 window개의 인접 청크 탐색
            for offset in range(-window, window + 1):
                if offset == 0:
                    continue
                neighbor_idx = chunk_idx + offset
                if neighbor_idx < 0:
                    continue
                neighbor_key = f"{doc_id}_{neighbor_idx}"
                if neighbor_key in existing_keys:
                    continue

                # BM25 인덱스에서 인접 청크 조회
                bm25_idx = self._chunk_lookup.get(neighbor_key)
                if bm25_idx is not None:
                    neighbor_chunk = self.bm25_chunks[bm25_idx]
                    # 원본보다 약간 낮은 점수 부여 (정렬 시 원본 뒤에 배치)
                    adjacent.append({
                        "text": neighbor_chunk["text"],
                        "metadata": neighbor_chunk["metadata"],
                        "score": item["score"] * 0.5,
                        "sources": ["adjacent"],
                    })
                    existing_keys.add(neighbor_key)

        if adjacent:
            logger.info("인접 청크 %d개 추가", len(adjacent))

        combined = results + adjacent
        combined.sort(key=lambda x: x["score"], reverse=True)
        return combined
