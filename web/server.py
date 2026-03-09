"""FastAPI 서버 — XCath RAG Web UI backend"""
import asyncio
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from sse_starlette.sse import EventSourceResponse
from pydantic import BaseModel

from src.pipeline import RAGPipeline
from src.config import INDEX_DIR, CHROMA_DIR, BM25_PATH, MANIFEST_PATH, PROJECT_ROOT

# 로그 설정: 서버 시작 시 기존 로그 삭제 후 새로 생성
_log_file = PROJECT_ROOT / "server.log"
if _log_file.exists():
    _log_file.unlink()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
    datefmt="%H:%M:%S",
    handlers=[logging.FileHandler(str(_log_file), encoding="utf-8")],
)
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 무중단 증분 인덱싱: _pending/ → 라이브 인덱스 swap
# ---------------------------------------------------------------------------

def _apply_pending_index() -> bool:
    """index/_pending/ 가 있으면 라이브 인덱스로 교체.

    교체 대상: chroma/, bm25.pkl, manifest.json
    반환: 교체 발생 여부
    """
    import shutil

    pending = INDEX_DIR / "_pending"
    if not pending.exists():
        return False

    logger.info("_pending/ 감지: 라이브 인덱스 교체 시작")
    swap_map = {
        "chroma":        CHROMA_DIR,
        "bm25.pkl":      BM25_PATH,
        "manifest.json": MANIFEST_PATH,
    }

    for name, live_path in swap_map.items():
        src = pending / name
        if not src.exists():
            continue
        if live_path.is_dir():
            shutil.rmtree(live_path)
        elif live_path.is_file():
            live_path.unlink()
        shutil.move(str(src), str(live_path))
        logger.info("  교체 완료: %s", name)

    shutil.rmtree(pending, ignore_errors=True)
    logger.info("_pending/ → 라이브 인덱스 교체 완료")
    return True


# ---------------------------------------------------------------------------
# Lifespan: GPU 모델 1회 로드
# ---------------------------------------------------------------------------
_pipeline: RAGPipeline | None = None
_semaphore: asyncio.Semaphore | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _pipeline, _semaphore
    # 무중단 증분 빌드 결과가 있으면 먼저 swap
    swapped = _apply_pending_index()
    if swapped:
        logger.info("새 인덱스 적용 완료 (shadow build)")
    logger.info("RAG Pipeline 로딩 시작…")
    _pipeline = RAGPipeline()
    _semaphore = asyncio.Semaphore(2)  # GPU OOM 방지
    logger.info("RAG Pipeline 로딩 완료")
    yield
    if _pipeline:
        _pipeline.event_bus.stop()
    _pipeline = None


app = FastAPI(title="XCath RAG", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------


class QueryRequest(BaseModel):
    question: str
    session_id: str | None = None
    question_type: str | None = None


class QueryResponse(BaseModel):
    answer: str
    citations: list[dict]
    session_id: str | None = None
    question_type: str
    retrieved_count: int
    reranked_count: int
    elapsed: float
    error: str | None = None
    sub_queries: list[str] | None = None


class SessionResponse(BaseModel):
    session_id: str


class RetrieveRequest(BaseModel):
    question: str
    top_k: int | None = None
    rerank_top_k: int | None = None
    decompose: bool = False


class RetrieveResponse(BaseModel):
    chunks: list[dict]
    retrieved_count: int
    reranked_count: int
    elapsed: float
    sub_queries: list[str] | None = None


class HealthResponse(BaseModel):
    status: str
    chunks: int


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@app.post("/api/sessions", response_model=SessionResponse)
async def create_session():
    """OpenCode 세션 생성"""
    assert _pipeline is not None
    try:
        sid = await asyncio.to_thread(_pipeline.create_session)
        return SessionResponse(session_id=sid)
    except Exception as e:
        logger.error("세션 생성 실패: %s", e)
        raise HTTPException(status_code=502, detail=str(e))

@app.delete("/api/sessions/{session_id}", status_code=204)
async def delete_session(session_id: str):
    """OpenCode 세션 삭제 (fire-and-forget)"""
    assert _pipeline is not None
    try:
        await asyncio.to_thread(_pipeline.delete_session, session_id)
    except Exception as e:
        logger.warning("세션 삭제 실패 (무시): %s", e)
    _pipeline.event_bus.unsubscribe(session_id)



@app.post("/api/query", response_model=QueryResponse)
async def query(req: QueryRequest):
    """RAG 질의"""
    assert _pipeline is not None and _semaphore is not None

    if not req.question.strip():
        raise HTTPException(status_code=400, detail="question is empty")

    async with _semaphore:
        result = await asyncio.to_thread(
            _pipeline.query,
            req.question,
            req.question_type,
            req.session_id,
        )

    return QueryResponse(
        answer=result["answer"],
        citations=result["citations"],
        session_id=result.get("session_id"),
        question_type=result["question_type"],
        retrieved_count=result["retrieved_count"],
        reranked_count=result["reranked_count"],
        elapsed=result["elapsed"],
        error=result.get("error"),
        sub_queries=result.get("sub_queries"),
    )


@app.post("/api/query/instant", response_model=QueryResponse)
async def query_instant(req: QueryRequest):
    """단발성 RAG 질의: 세션 생성 → 질의 → 세션 삭제를 자동 수행.

    request body의 session_id는 무시됩니다.
    """
    assert _pipeline is not None and _semaphore is not None

    if not req.question.strip():
        raise HTTPException(status_code=400, detail="question is empty")

    # 1. 세션 생성
    try:
        sid = await asyncio.to_thread(_pipeline.create_session)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"session create failed: {e}")

    # 2. 질의
    try:
        async with _semaphore:
            result = await asyncio.to_thread(
                _pipeline.query,
                req.question,
                req.question_type,
                sid,
            )
    finally:
        # 3. 세션 삭제 (질의 성공/실패 무관)
        try:
            await asyncio.to_thread(_pipeline.delete_session, sid)
        except Exception:
            pass
        _pipeline.event_bus.unsubscribe(sid)

    return QueryResponse(
        answer=result["answer"],
        citations=result["citations"],
        session_id=None,
        question_type=result["question_type"],
        retrieved_count=result["retrieved_count"],
        reranked_count=result["reranked_count"],
        elapsed=result["elapsed"],
        error=result.get("error"),
        sub_queries=result.get("sub_queries"),
    )


@app.get("/api/query/stream")
async def query_stream(
    question: str = Query(..., min_length=1),
    session_id: str | None = Query(None),
    question_type: str | None = Query(None),
):
    """SSE 스트리밍 RAG 질의.

    이벤트:
      event: status  — {"step": "retrieving|reranking|generating", ...}
      event: delta   — {"text": "증분 텍스트"}
      event: done    — {"answer": "...", "citations": [...], ...}
      event: error   — {"message": "에러 내용"}
    """
    assert _pipeline is not None and _semaphore is not None

    async def event_generator():
        q: asyncio.Queue = asyncio.Queue()
        loop = asyncio.get_event_loop()

        def _run_pipeline():
            try:
                for evt in _pipeline.query_stream(question, question_type, session_id):
                    loop.call_soon_threadsafe(q.put_nowait, evt)
            except Exception as e:
                loop.call_soon_threadsafe(
                    q.put_nowait, {"event": "error", "message": str(e)}
                )
            finally:
                loop.call_soon_threadsafe(q.put_nowait, None)  # sentinel

        async with _semaphore:
            task = asyncio.create_task(asyncio.to_thread(_run_pipeline))

            while True:
                item = await q.get()
                if item is None:
                    break
                event_name = item.pop("event", "message")
                yield {"event": event_name, "data": json.dumps(item, ensure_ascii=False)}

            await task

    return EventSourceResponse(event_generator())


@app.post("/api/retrieve", response_model=RetrieveResponse)
async def retrieve(req: RetrieveRequest):
    """검색+리랭킹만 수행하여 원본 청크를 반환 (LLM 생성 없음).

    decompose=True이면 쿼리를 서브쿼리로 분해 후 각각 검색하여 병합합니다.
    """
    assert _pipeline is not None and _semaphore is not None

    if not req.question.strip():
        raise HTTPException(status_code=400, detail="question is empty")

    from src.config import (
        RETRIEVAL_TOP_K, RERANK_TOP_K, CONTEXT_WINDOW,
        RERANK_ADAPTIVE, RERANK_MIN_K, RERANK_MAX_K,
        RERANK_SCORE_THRESHOLD, RERANK_GAP_THRESHOLD,
    )

    top_k = req.top_k or RETRIEVAL_TOP_K
    rerank_top_k = req.rerank_top_k or RERANK_TOP_K

    import time

    start = time.time()
    sub_queries: list[str] | None = None

    async with _semaphore:
        # 쿼리 분해 (decompose=True & decomposer 존재 시)
        if req.decompose and hasattr(_pipeline, "decomposer") and _pipeline.decomposer is not None:
            decomp_result = await asyncio.to_thread(
                _pipeline.decomposer.decompose, req.question,
            )
            sub_queries = decomp_result if isinstance(decomp_result, list) else [req.question]

            # 서브쿼리별 검색 후 중복 제거 병합
            seen_ids: set[str] = set()
            retrieved: list[dict] = []
            for sq in sub_queries:
                sq_results = await asyncio.to_thread(
                    _pipeline.retriever.search, sq, top_k, CONTEXT_WINDOW,
                )
                for chunk in sq_results:
                    chunk_id = chunk.get("metadata", {}).get("id", id(chunk))
                    if chunk_id not in seen_ids:
                        seen_ids.add(chunk_id)
                        retrieved.append(chunk)
        else:
            retrieved = await asyncio.to_thread(
                _pipeline.retriever.search, req.question, top_k, CONTEXT_WINDOW,
            )

        # Adaptive reranking 또는 기존 reranking
        if RERANK_ADAPTIVE:
            reranked = await asyncio.to_thread(
                _pipeline.reranker.rerank_adaptive,
                req.question, retrieved,
                min_k=RERANK_MIN_K, max_k=RERANK_MAX_K,
                score_threshold=RERANK_SCORE_THRESHOLD,
                gap_threshold=RERANK_GAP_THRESHOLD,
            )
        else:
            reranked = await asyncio.to_thread(
                _pipeline.reranker.rerank, req.question, retrieved, rerank_top_k,
            )

    chunks = [
        {
            "text": item["text"],
            "metadata": item["metadata"],
            "score": item.get("score", 0),
        }
        for item in reranked
    ]

    return RetrieveResponse(
        chunks=chunks,
        retrieved_count=len(retrieved),
        reranked_count=len(reranked),
        elapsed=round(time.time() - start, 3),
        sub_queries=sub_queries,
    )


@app.get("/api/health", response_model=HealthResponse)
async def health():
    """서버 상태 확인"""
    if _pipeline is None:
        raise HTTPException(status_code=503, detail="Pipeline not ready")

    chunk_count = 0
    try:
        chunk_count = _pipeline.retriever.collection.count()
    except Exception:
        pass

    return HealthResponse(status="ok", chunks=chunk_count)


# ---------------------------------------------------------------------------
# Static files (SPA)
# ---------------------------------------------------------------------------
from pathlib import Path

_static_dir = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=str(_static_dir)), name="static")


@app.get("/")
async def index():
    return FileResponse(str(_static_dir / "index.html"))
