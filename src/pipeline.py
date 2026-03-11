"""RAG 파이프라인 모듈"""
import logging
import time
from collections.abc import Generator as GenType
from queue import Empty

from src.config import (
    EMBEDDING_MODEL, CHROMA_DIR, BM25_PATH,
    RERANKER_MODEL, RETRIEVAL_TOP_K, RERANK_TOP_K, CONTEXT_WINDOW,
    LLM_BASE_URL, LLM_PROVIDER, LLM_MODEL,
    RERANK_ADAPTIVE, RERANK_MIN_K, RERANK_MAX_K,
    RERANK_SCORE_THRESHOLD, RERANK_GAP_THRESHOLD,
    QUERY_DECOMPOSITION, QUERY_DECOMP_MAX_QUERIES, QUERY_DECOMP_MODEL,
)
from src.retriever import Retriever
from src.reranker import Reranker
from src.generator import Generator, classify_question
from src.event_bus import EventBus
from src.query_decomposer import QueryDecomposer

logger = logging.getLogger(__name__)

# 간단한 인사/잡담 — RAG 검색 불필요
_CHITCHAT_PATTERNS = {
    "안녕", "안녕하세요", "반갑습니다", "하이", "헬로", "hi", "hello",
    "감사합니다", "감사", "고마워", "고맙습니다", "ㄱㅅ", "ㅎㅇ",
    "네", "아니오", "예", "응", "ㅇㅇ", "ㄴㄴ", "ㅎㅎ", "ㅋㅋ",
    "잘 부탁", "도움", "테스트",
}


def _is_chitchat(question: str) -> bool:
    """RAG 검색 없이 LLM에 직접 전달해도 되는 간단 질의인지 판별."""
    q = question.strip().rstrip("?!.~").strip()
    if len(q) <= 10 and q in _CHITCHAT_PATTERNS:
        return True
    # 매우 짧은 질의 (3자 이하)는 잡담 가능성 높음
    if len(q) <= 3:
        return True
    return False


class RAGPipeline:
    def __init__(self):
        """Retriever, Reranker, Generator, EventBus 초기화."""
        logger.info("RAG Pipeline 초기화 시작")

        self.retriever = Retriever(
            embedding_model=EMBEDDING_MODEL,
            chroma_dir=CHROMA_DIR,
            bm25_path=BM25_PATH,
        )

        self.reranker = Reranker(model_name=RERANKER_MODEL)

        self.generator = Generator(
            base_url=LLM_BASE_URL,
            provider=LLM_PROVIDER,
            model=LLM_MODEL,
        )

        if QUERY_DECOMPOSITION:
            self.decomposer = QueryDecomposer(
                base_url=LLM_BASE_URL,
                model=QUERY_DECOMP_MODEL,
                provider=LLM_PROVIDER,
            )
        else:
            self.decomposer = None

        self.event_bus = EventBus(base_url=LLM_BASE_URL)
        self.event_bus.start()

        logger.info("RAG Pipeline 초기화 완료")

    def create_session(self) -> str:
        """새 세션 생성"""
        return self.generator.create_session()

    def delete_session(self, session_id: str):
        """세션 삭제"""
        self.generator.delete_session(session_id)

    def query(
        self,
        question: str,
        question_type: str | None = None,
        session_id: str | None = None,
    ) -> dict:
        """
        질문을 받아 RAG 파이프라인 실행.

        흐름: question → decompose → retrieve → rerank → generate → 답변+출처

        question_type: "factual" | "procedural" | "comparative" | None
            None이면 generator에서 자동 분류.
        session_id: 대화 맥락을 유지할 세션 ID.

        반환: {
            "question": str,
            "answer": str,
            "citations": list[dict],
            "question_type": str,
            "retrieved_count": int,
            "reranked_count": int,
            "elapsed": float,
            "error": str|None,
            "sub_queries": list[str]|None,
        }
        """
        start = time.time()

        # 0. 간단 인사/잡담 — RAG 건너뛰고 LLM 직접 응답
        if _is_chitchat(question):
            logger.info("잡담 감지, RAG 생략: %s", question[:30])
            result = self.generator.generate(
                question, [],
                question_type="chitchat",
                session_id=session_id,
            )
            elapsed = time.time() - start
            return {
                "question": question,
                "answer": result["answer"],
                "citations": [],
                "question_type": "chitchat",
                "session_id": result.get("session_id"),
                "retrieved_count": 0,
                "reranked_count": 0,
                "elapsed": elapsed,
                "error": None,
                "sub_queries": None,
                "debug": result.get("debug"),
            }

        # 0b. Query Decomposition
        if self.decomposer:
            logger.info("쿼리 분해 시작: %s", question[:50])
            sub_queries = self.decomposer.decompose(question, max_queries=QUERY_DECOMP_MAX_QUERIES)
            logger.info("쿼리 분해 완료: %d개 서브쿼리", len(sub_queries))
        else:
            sub_queries = [question]

        # 1. 하이브리드 검색 (서브쿼리별 검색 후 병합)
        all_retrieved = []
        seen_keys: set[str] = set()
        for sq in sub_queries:
            logger.info("검색: %s", sq[:50])
            chunks = self.retriever.search(sq, top_k=RETRIEVAL_TOP_K, context_window=CONTEXT_WINDOW)
            for chunk in chunks:
                meta = chunk.get("metadata", {})
                key = f"{meta.get('doc_id', '')}_{meta.get('chunk_index', '')}"
                if key not in seen_keys:
                    seen_keys.add(key)
                    all_retrieved.append(chunk)
        logger.info("검색 완료: %d 고유 청크 (서브쿼리 %d개)", len(all_retrieved), len(sub_queries))
        retrieved = all_retrieved

        if not retrieved:
            elapsed = time.time() - start
            return {
                "question": question,
                "answer": "관련 문서를 찾을 수 없습니다.",
                "citations": [],
                "question_type": question_type or classify_question(question),
                "retrieved_count": 0,
                "reranked_count": 0,
                "elapsed": elapsed,
                "error": None,
                "sub_queries": sub_queries if len(sub_queries) > 1 else None,
            }

        # 2. Reranker (원본 질문 기준)
        if RERANK_ADAPTIVE:
            logger.info("Rerank(adaptive) 시작: %d 청크", len(retrieved))
            reranked = self.reranker.rerank_adaptive(
                question, retrieved,
                min_k=RERANK_MIN_K, max_k=RERANK_MAX_K,
                score_threshold=RERANK_SCORE_THRESHOLD,
                gap_threshold=RERANK_GAP_THRESHOLD,
            )
        else:
            logger.info("Rerank 시작: %d → top %d", len(retrieved), RERANK_TOP_K)
            reranked = self.reranker.rerank(question, retrieved, top_k=RERANK_TOP_K)
        logger.info("Rerank 완료: %d 청크", len(reranked))

        # 3. LLM 생성
        logger.info("LLM 생성 시작")
        result = self.generator.generate(
            question,
            reranked,
            question_type=question_type,
            session_id=session_id,
        )

        elapsed = time.time() - start

        return {
            "question": question,
            "answer": result["answer"],
            "citations": result["citations"],
            "question_type": result["question_type"],
            "session_id": result.get("session_id"),
            "retrieved_count": len(retrieved),
            "reranked_count": len(reranked),
            "elapsed": elapsed,
            "error": result.get("error"),
            "sub_queries": sub_queries if len(sub_queries) > 1 else None,
            "debug": result.get("debug"),
        }

    def query_stream(
        self,
        question: str,
        question_type: str | None = None,
        session_id: str | None = None,
    ) -> GenType[dict, None, None]:
        """SSE 스트리밍용 제너레이터.

        yield 이벤트:
          {"event": "status", "step": "decomposing"}
          {"event": "status", "step": "retrieving", "sub_query_count": int}
          {"event": "status", "step": "reranking", "retrieved_count": int}
          {"event": "status", "step": "generating", "reranked_count": int}
          {"event": "done",   "answer": str, "citations": [...], "session_id": str,
           "question_type": str, "elapsed": float, "sub_queries": list|None}
          {"event": "error",  "message": str}
        """
        start = time.time()

        # 0. 간단 인사/잡담 — RAG 건너뛰고 LLM 직접 응답
        if _is_chitchat(question):
            logger.info("잡담 감지 (stream), RAG 생략: %s", question[:30])
            yield {"event": "status", "step": "generating"}
            result = self.generator.generate(
                question, [],
                question_type="chitchat",
                session_id=session_id,
            )
            elapsed = time.time() - start
            yield {
                "event": "done",
                "answer": result["answer"],
                "citations": [],
                "session_id": result.get("session_id"),
                "question_type": "chitchat",
                "elapsed": elapsed,
                "sub_queries": None,
                "debug": result.get("debug"),
            }
            return

        # 0b. Query Decomposition
        if self.decomposer:
            yield {"event": "status", "step": "decomposing"}
            sub_queries = self.decomposer.decompose(question, max_queries=QUERY_DECOMP_MAX_QUERIES)
        else:
            sub_queries = [question]

        # 1. 검색 (서브쿼리별 검색 후 병합)
        yield {"event": "status", "step": "retrieving", "sub_query_count": len(sub_queries)}
        all_retrieved = []
        seen_keys: set[str] = set()
        for sq in sub_queries:
            chunks = self.retriever.search(
                sq, top_k=RETRIEVAL_TOP_K, context_window=CONTEXT_WINDOW,
            )
            for chunk in chunks:
                meta = chunk.get("metadata", {})
                key = f"{meta.get('doc_id', '')}_{meta.get('chunk_index', '')}"
                if key not in seen_keys:
                    seen_keys.add(key)
                    all_retrieved.append(chunk)
        retrieved = all_retrieved

        if not retrieved:
            yield {
                "event": "done",
                "answer": "관련 문서를 찾을 수 없습니다.",
                "citations": [],
                "session_id": session_id,
                "question_type": question_type or classify_question(question),
                "elapsed": time.time() - start,
                "sub_queries": sub_queries if len(sub_queries) > 1 else None,
            }
            return

        # 2. 리랭킹 (원본 질문 기준)
        yield {"event": "status", "step": "reranking", "retrieved_count": len(retrieved)}
        if RERANK_ADAPTIVE:
            reranked = self.reranker.rerank_adaptive(
                question, retrieved,
                min_k=RERANK_MIN_K, max_k=RERANK_MAX_K,
                score_threshold=RERANK_SCORE_THRESHOLD,
                gap_threshold=RERANK_GAP_THRESHOLD,
            )
        else:
            reranked = self.reranker.rerank(question, retrieved, top_k=RERANK_TOP_K)

        # 3. LLM 생성 (blocking — EventBus 스트리밍 대신 안정적인 동기 방식 사용)
        yield {"event": "status", "step": "generating", "reranked_count": len(reranked)}

        try:
            result = self.generator.generate(
                question, reranked,
                question_type=question_type,
                session_id=session_id,
            )
        except Exception as e:
            logger.error("generate 실패: %s", e)
            yield {"event": "error", "message": str(e)}
            return

        elapsed = time.time() - start
        yield {
            "event": "done",
            "answer": result["answer"],
            "citations": result["citations"],
            "session_id": result.get("session_id"),
            "question_type": result["question_type"],
            "elapsed": elapsed,
            "sub_queries": sub_queries if len(sub_queries) > 1 else None,
            "debug": result.get("debug"),
        }
