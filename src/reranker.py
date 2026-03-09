"""청크 재정렬 모듈 (Cross-Encoder)"""
import logging

import torch
from sentence_transformers import CrossEncoder

logger = logging.getLogger(__name__)


class Reranker:
    def __init__(self, model_name: str):
        """
        model_name: HuggingFace 모델명 (예: "dragonkue/bge-reranker-v2-m3-ko")
        """
        logger.info("Reranker 모델 로딩: %s", model_name)
        device = "cuda" if torch.cuda.is_available() else "cpu"
        self.model = CrossEncoder(model_name, device=device, model_kwargs={"torch_dtype": torch.float16})
        logger.info("Reranker 디바이스: %s", device)
        logger.info("Reranker 모델 로딩 완료")

    def rerank(self, query: str, chunks: list[dict], top_k: int = 5) -> list[dict]:
        """
        검색 결과를 Cross-Encoder로 재정렬.

        chunks: [{"text": str, "metadata": dict, "score": float, ...}]
        반환: 상위 top_k개, 각 chunk에 "rerank_score" 추가
        """
        if not chunks:
            return []

        # (query, chunk_text) 쌍 생성 — 긴 텍스트는 truncate (토크나이징 비용 절감)
        max_chars = 1500  # ~500 tokens, CrossEncoder max_length에 맞춤
        pairs = [(query, chunk["text"][:max_chars]) for chunk in chunks]

        # Cross-encoder 점수 계산 (batch_size=4: 6GB VRAM에서 긴 텍스트 OOM 방지)
        scores = self.model.predict(pairs, batch_size=4)

        # 점수를 각 chunk에 부여
        for chunk, score in zip(chunks, scores):
            chunk["rerank_score"] = float(score)

        # 점수 내림차순 정렬 → 상위 top_k
        ranked = sorted(chunks, key=lambda x: x["rerank_score"], reverse=True)

        logger.info("Rerank 완료: %d → %d 청크", len(chunks), min(top_k, len(ranked)))
        return ranked[:top_k]

    def rerank_adaptive(
        self,
        query: str,
        chunks: list[dict],
        *,
        min_k: int = 5,
        max_k: int = 15,
        score_threshold: float = 0.2,
        gap_threshold: float = 0.08,
    ) -> list[dict]:
        """검색 결과를 Cross-Encoder로 재정렬 후, 점수 기반으로 동적 개수 선택.

        선택 전략 (순서대로 적용):
          1. score_threshold 미만 청크 제거
          2. 연속 청크 간 점수 급락(gap_threshold) 지점에서 컷
          3. min_k ~ max_k 범위로 클램핑

        반환: 선택된 청크 리스트, 각 chunk에 "rerank_score" 추가
        """
        if not chunks:
            return []

        max_chars = 1500
        pairs = [(query, chunk["text"][:max_chars]) for chunk in chunks]
        scores = self.model.predict(pairs, batch_size=4)

        for chunk, score in zip(chunks, scores):
            chunk["rerank_score"] = float(score)

        ranked = sorted(chunks, key=lambda x: x["rerank_score"], reverse=True)

        # 1단계: score threshold로 필터
        candidates = [c for c in ranked if c["rerank_score"] >= score_threshold]

        # 2단계: score gap 감지 — 급락 지점에서 컷
        if len(candidates) > 1:
            cut_at = len(candidates)
            for i in range(1, len(candidates)):
                gap = candidates[i - 1]["rerank_score"] - candidates[i]["rerank_score"]
                if gap >= gap_threshold and i >= min_k:
                    cut_at = i
                    break
            candidates = candidates[:cut_at]

        # 3단계: min/max 클램핑 (ranked 전체에서 min_k 보장)
        if len(candidates) < min_k:
            candidates = ranked[:min_k]
        elif len(candidates) > max_k:
            candidates = candidates[:max_k]

        logger.info(
            "Rerank(adaptive) 완료: %d → %d 청크 (scores: %.2f ~ %.2f)",
            len(chunks),
            len(candidates),
            candidates[0]["rerank_score"] if candidates else 0,
            candidates[-1]["rerank_score"] if candidates else 0,
        )
        return candidates
