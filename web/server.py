"""FastAPI 서버 — RAG Platform Web UI backend

Setup mode: .env 미설정 / 인덱스 미빌드 시에도 서버 동작
Admin API: 인덱스 상태, 리인덱싱, 설정 관리
Dynamic routing: 설정 여부에 따라 setup.html / index.html 분기
"""
import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from sse_starlette.sse import EventSourceResponse
from pydantic import BaseModel

import httpx

from src.config import PROJECT_ROOT, CATEGORIZE_PATH, CATEGORIZE_BATCH_SIZE, LLM_BASE_URL
from src.loader import SUPPORTED_EXTENSIONS

# 로그 설정: 서버 시작 시 기존 로그 삭제 후 새로 생성
_log_file = PROJECT_ROOT / "server.log"
try:
    if _log_file.exists():
        _log_file.unlink()
except OSError:
    pass  # 다른 프로세스가 사용 중이면 무시 (append로 계속 기록)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
    datefmt="%H:%M:%S",
    handlers=[logging.FileHandler(str(_log_file), encoding="utf-8")],
)
logger = logging.getLogger(__name__)

# .env 파일 경로
_ENV_PATH = PROJECT_ROOT / ".env"


# ---------------------------------------------------------------------------
# 설정 상태 확인 헬퍼
# ---------------------------------------------------------------------------

def _is_configured() -> bool:
    """.env 파일이 존재하고 SOURCE_ROOT가 설정되어 있는지 확인"""
    if not _ENV_PATH.is_file():
        return False
    env_vars = _parse_env_file()
    return bool(env_vars.get("SOURCE_ROOT"))


def _is_indexed() -> bool:
    """chroma/ 디렉토리에 데이터가 있는지 확인"""
    from src.config import CHROMA_DIR
    if not CHROMA_DIR.is_dir():
        return False
    # chroma 디렉토리가 비어있지 않으면 인덱싱된 것으로 간주
    return any(CHROMA_DIR.iterdir())


def _parse_env_file() -> dict[str, str]:
    """.env 파일을 파싱하여 key=value 딕셔너리 반환"""
    result: dict[str, str] = {}
    if not _ENV_PATH.is_file():
        return result
    for line in _ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        result[key.strip()] = value.strip()
    return result


def _reload_config():
    """서버 실행 중 .env가 변경된 경우, src.config 모듈의 값을 갱신"""
    import importlib
    import src.config as cfg_mod
    # .env 재로드
    from dotenv import load_dotenv
    load_dotenv(cfg_mod.PROJECT_ROOT / ".env", override=True)
    # config 모듈 재로드 (모든 상수 재계산)
    importlib.reload(cfg_mod)
    logger.info("config 재로드 완료: SOURCE_ROOT=%s, CHROMA_DIR=%s", cfg_mod.SOURCE_ROOT, cfg_mod.CHROMA_DIR)


def _write_env_file(config: dict[str, str]) -> None:
    """.env 파일에 설정 기록 (기존 값 유지하며 업데이트)"""
    existing = _parse_env_file()
    existing.update(config)

    lines = ["# RAG 시스템 설정 (자동 생성)"]
    for key, value in existing.items():
        lines.append(f"{key}={value}")
    lines.append("")

    _ENV_PATH.write_text("\n".join(lines), encoding="utf-8")


# ---------------------------------------------------------------------------
# 무중단 증분 인덱싱: _pending/ → 라이브 인덱스 swap
# ---------------------------------------------------------------------------

def _apply_pending_index() -> bool:
    """index/_pending/ 가 있으면 라이브 인덱스로 교체.

    교체 대상: chroma/, bm25.pkl, manifest.json
    반환: 교체 발생 여부
    """
    import shutil
    from src.config import INDEX_DIR, CHROMA_DIR, BM25_PATH, MANIFEST_PATH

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
# Lifespan: GPU 모델 1회 로드 (실패 시 _pipeline = None, 서버는 계속 동작)
# ---------------------------------------------------------------------------
_pipeline = None  # RAGPipeline | None
_semaphore: asyncio.Semaphore | None = None


async def _opencode_session_watchdog():
    """주기적으로 오래된 OpenCode 세션을 정리 (누적 시 서버 hang 방지)."""
    INTERVAL = 60  # 1분
    STALE_MS = 300_000  # 5분 (밀리초)
    while True:
        await asyncio.sleep(INTERVAL)
        try:
            now_ms = int(time.time() * 1000)
            async with httpx.AsyncClient() as client:
                resp = await client.get(f"{LLM_BASE_URL}/session", timeout=5)
                if resp.status_code != 200:
                    continue
                sessions = resp.json()
                if isinstance(sessions, dict):
                    sessions = sessions.get("sessions", sessions.get("data", []))
                deleted = 0
                for s in sessions:
                    updated = s.get("time", {}).get("updated", 0)
                    if now_ms - updated > STALE_MS:
                        sid = s.get("id", "")
                        if sid:
                            try:
                                await client.delete(f"{LLM_BASE_URL}/session/{sid}", timeout=3)
                                deleted += 1
                            except Exception:
                                pass
                if deleted:
                    logger.info("OpenCode 세션 와치독: %d개 만료 세션 삭제", deleted)
        except Exception:
            pass


async def _cleanup_opencode_sessions():
    """서버 시작 시 기존 OpenCode 세션 전체 정리."""
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(f"{LLM_BASE_URL}/session", timeout=5)
            if resp.status_code != 200:
                return
            sessions = resp.json()
            if isinstance(sessions, dict):
                sessions = sessions.get("sessions", sessions.get("data", []))
            for s in sessions:
                sid = s.get("id", "")
                if sid:
                    try:
                        await client.delete(f"{LLM_BASE_URL}/session/{sid}", timeout=3)
                    except Exception:
                        pass
            if sessions:
                logger.info("OpenCode 기존 세션 %d개 정리 완료", len(sessions))
    except Exception:
        pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _pipeline, _semaphore
    _semaphore = asyncio.Semaphore(2)  # GPU OOM 방지

    # OpenCode 기존 세션 정리
    await _cleanup_opencode_sessions()

    # 무중단 증분 빌드 결과가 있으면 먼저 swap
    try:
        swapped = _apply_pending_index()
        if swapped:
            logger.info("새 인덱스 적용 완료 (shadow build)")
    except Exception as e:
        logger.warning("_pending/ 인덱스 swap 실패: %s", e)

    # Pipeline 로드 시도 (설정 미완료 또는 인덱스 없으면 None으로 유지)
    if _is_configured() and _is_indexed():
        try:
            from src.pipeline import RAGPipeline
            logger.info("RAG Pipeline 로딩 시작…")
            _pipeline = RAGPipeline()
            logger.info("RAG Pipeline 로딩 완료")
        except Exception as e:
            logger.warning("RAG Pipeline 로딩 실패 (setup 모드로 동작): %s", e)
            _pipeline = None
    else:
        logger.info("설정 미완료 또는 인덱스 없음 — setup 모드로 시작")

    # 세션 와치독 시작
    watchdog_task = asyncio.create_task(_opencode_session_watchdog())

    yield

    watchdog_task.cancel()
    if _pipeline:
        try:
            _pipeline.event_bus.stop()
        except Exception:
            pass
    _pipeline = None


app = FastAPI(title="Dobby", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Pipeline guard 헬퍼
# ---------------------------------------------------------------------------

def _require_pipeline():
    """Pipeline이 로드되지 않았으면 503 반환, OpenCode도 확인"""
    if _pipeline is None:
        raise HTTPException(
            status_code=503,
            detail="Pipeline not ready. 설정을 완료하고 인덱싱을 먼저 실행하세요.",
        )
    _require_opencode()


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
    debug: dict | None = None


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
    pipeline_ready: bool = False


# ---------------------------------------------------------------------------
# Setup API models
# ---------------------------------------------------------------------------

class SetupScanRequest(BaseModel):
    path: str


class SetupCategorizeRequest(BaseModel):
    path: str
    mode: str = "folder"  # "folder" | "llm"
    classify_llm_base_url: str | None = None
    classify_llm_model: str | None = None


class SetupTestLlmRequest(BaseModel):
    base_url: str
    model: str


class SetupSaveRequest(BaseModel):
    source_root: str
    company_name: str = "사내"
    llm_base_url: str | None = None
    llm_model: str | None = None
    classify_llm_base_url: str | None = None
    classify_llm_model: str | None = None
    decomp_llm_model: str | None = None
    embedding_model: str = "dragonkue/BGE-m3-ko"
    reranker_model: str = "dragonkue/bge-reranker-v2-m3-ko"
    excluded_folders: list[str] = []
    selected_categories: list[str] | None = None


# ---------------------------------------------------------------------------
# Admin API models
# ---------------------------------------------------------------------------

class AdminSettingsUpdate(BaseModel):
    company_name: str | None = None
    llm_base_url: str | None = None
    llm_model: str | None = None
    classify_llm_base_url: str | None = None
    classify_llm_model: str | None = None
    decomp_llm_model: str | None = None
    embedding_model: str | None = None
    reranker_model: str | None = None
    source_root: str | None = None


class ReindexRequest(BaseModel):
    full: bool = False


# ---------------------------------------------------------------------------
# OpenCode LLM 서버 상태 관리
# ---------------------------------------------------------------------------
_opencode_auth_process: subprocess.Popen | None = None


async def _check_opencode_available() -> dict:
    """OpenCode 서버 상태 확인.

    Returns:
        {"server_running": bool, "authenticated": bool, "providers": list[str]}
    """
    env_vars = _parse_env_file()
    base_url = env_vars.get("LLM_BASE_URL", "http://localhost:4096").rstrip("/")
    result = {"server_running": False, "authenticated": False, "providers": []}
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(f"{base_url}/global/health", timeout=5.0)
            if resp.status_code != 200:
                return result
            result["server_running"] = True

            # provider 연결 상태 확인
            resp = await client.get(f"{base_url}/provider", timeout=5.0)
            if resp.status_code == 200:
                data = resp.json()
                connected = data.get("connected", [])
                if isinstance(connected, list) and len(connected) > 0:
                    result["authenticated"] = True
                    result["providers"] = [
                        p.get("name", p.get("id", "unknown"))
                        if isinstance(p, dict) else str(p)
                        for p in connected
                    ]
            return result
    except Exception:
        return result


def _require_opencode():
    """OpenCode가 사용 불가하면 503 반환 (동기 체크)"""
    import urllib.request
    env_vars = _parse_env_file()
    base_url = env_vars.get("LLM_BASE_URL", "http://localhost:4096").rstrip("/")
    try:
        req = urllib.request.Request(f"{base_url}/global/health", method="GET")
        with urllib.request.urlopen(req, timeout=3) as resp:
            if resp.status != 200:
                raise HTTPException(
                    status_code=503,
                    detail="OpenCode LLM 서버가 인증되지 않았습니다. 설정 페이지에서 인증을 완료하세요.",
                )
    except (urllib.error.URLError, OSError):
        raise HTTPException(
            status_code=503,
            detail="OpenCode LLM 서버에 연결할 수 없습니다. 서버가 실행 중인지 확인하세요.",
        )


# ---------------------------------------------------------------------------
# Setup API Endpoints
# ---------------------------------------------------------------------------


@app.get("/api/setup/status")
async def setup_status():
    """설정 상태 확인 (OpenCode 인증 상태 포함)"""
    oc = await _check_opencode_available()
    return {
        "configured": _is_configured(),
        "indexed": _is_indexed(),
        "opencode_available": oc["authenticated"],
        "opencode_server_running": oc["server_running"],
        "opencode_providers": oc["providers"],
    }


@app.post("/api/setup/opencode/auth")
async def setup_opencode_auth():
    """OpenCode 인증 시작 — 서버 머신에서 브라우저를 열어 OAuth 로그인"""
    global _opencode_auth_process

    # 이미 실행 중이면 중복 방지
    if _opencode_auth_process is not None and _opencode_auth_process.poll() is None:
        return {"success": True, "message": "인증이 이미 진행 중입니다. 브라우저에서 로그인을 완료하세요."}

    # npx opencode auth login 실행
    try:
        _opencode_auth_process = subprocess.Popen(
            ["npx", "opencode", "auth", "login"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd=str(PROJECT_ROOT),
            encoding="utf-8",
            errors="replace",
        )
        logger.info("OpenCode auth login 프로세스 시작 (PID: %d)", _opencode_auth_process.pid)
        return {"success": True, "message": "인증 페이지가 브라우저에서 열립니다. 로그인을 완료하세요."}
    except FileNotFoundError:
        raise HTTPException(status_code=500, detail="npx를 찾을 수 없습니다. Node.js가 설치되어 있는지 확인하세요.")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"인증 시작 실패: {e}")


@app.get("/api/setup/opencode/status")
async def setup_opencode_status():
    """OpenCode 인증 상태 확인"""
    oc = await _check_opencode_available()

    auth_in_progress = (
        _opencode_auth_process is not None
        and _opencode_auth_process.poll() is None
    )

    return {
        "available": oc["authenticated"],
        "server_running": oc["server_running"],
        "providers": oc["providers"],
        "auth_in_progress": auth_in_progress,
    }


@app.post("/api/setup/opencode/logout")
async def setup_opencode_logout():
    """OpenCode 인증 로그아웃"""
    try:
        proc = subprocess.run(
            ["npx", "opencode", "auth", "logout"],
            capture_output=True,
            cwd=str(PROJECT_ROOT),
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        logger.info("OpenCode auth logout: %s", proc.stdout.strip())
        return {"success": True, "message": "로그아웃 완료. 재인증이 필요합니다."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"로그아웃 실패: {e}")


@app.get("/api/setup/opencode/models")
async def setup_opencode_models(base_url: str = Query("http://localhost:4096")):
    """OpenCode 서버에서 사용 가능한 모델 목록 조회.

    OpenCode API 우선, 실패 시 OpenAI 호환 /v1/models 폴백.
    """
    base = base_url.rstrip("/")
    models: list[dict] = []

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            # 1차: OpenCode /config/providers
            try:
                resp = await client.get(f"{base}/config/providers")
                if resp.status_code == 200:
                    data = resp.json()
                    models = _extract_models_from_providers(data)
                    if models:
                        return {"models": models}
            except Exception:
                pass

            # 2차: OpenCode /provider
            try:
                resp = await client.get(f"{base}/provider")
                if resp.status_code == 200:
                    data = resp.json()
                    models = _extract_models_from_provider(data)
                    if models:
                        return {"models": models}
            except Exception:
                pass

            # 3차: OpenAI 호환 /v1/models
            try:
                resp = await client.get(f"{base}/v1/models")
                if resp.status_code == 200:
                    data = resp.json()
                    for m in data.get("data", []):
                        models.append({"id": m.get("id", ""), "name": m.get("id", "")})
                    if models:
                        return {"models": models}
            except Exception:
                pass

        if not models:
            raise HTTPException(status_code=502, detail="사용 가능한 모델을 찾을 수 없습니다.")
        return {"models": models}

    except HTTPException:
        raise
    except httpx.ConnectError:
        raise HTTPException(status_code=502, detail=f"서버에 연결할 수 없습니다: {base_url}")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"모델 목록 조회 실패: {e}")


def _extract_models_from_providers(data: dict) -> list[dict]:
    """OpenCode /config/providers 응답에서 모델 목록 추출.

    응답 형식: { providers: {...}, default: { [key: string]: string } }
    providers는 provider별 모델 정보를 포함.
    """
    models: list[dict] = []
    seen: set[str] = set()

    providers = data.get("providers", {})

    # providers가 dict인 경우: { providerID: { models: {...}, ... } }
    if isinstance(providers, dict):
        for provider_id, provider_info in providers.items():
            if not isinstance(provider_info, dict):
                continue
            provider_models = provider_info.get("models", {})
            if isinstance(provider_models, dict):
                for model_id, model_info in provider_models.items():
                    if model_id not in seen:
                        seen.add(model_id)
                        name = model_id
                        if isinstance(model_info, dict):
                            name = model_info.get("name", model_id)
                        models.append({
                            "id": model_id,
                            "name": name,
                            "provider": provider_id,
                        })
            elif isinstance(provider_models, list):
                for m in provider_models:
                    mid = m.get("id", m.get("modelID", "")) if isinstance(m, dict) else str(m)
                    if mid and mid not in seen:
                        seen.add(mid)
                        models.append({
                            "id": mid,
                            "name": m.get("name", mid) if isinstance(m, dict) else mid,
                            "provider": provider_id,
                        })

    # providers가 list인 경우
    elif isinstance(providers, list):
        for p in providers:
            if not isinstance(p, dict):
                continue
            provider_id = p.get("id", p.get("providerID", ""))
            for m in p.get("models", []):
                mid = m.get("id", m.get("modelID", "")) if isinstance(m, dict) else str(m)
                if mid and mid not in seen:
                    seen.add(mid)
                    models.append({
                        "id": mid,
                        "name": m.get("name", mid) if isinstance(m, dict) else mid,
                        "provider": provider_id,
                    })

    # default에서도 모델 추출
    defaults = data.get("default", {})
    if isinstance(defaults, dict):
        for key, model_id in defaults.items():
            if isinstance(model_id, str) and model_id not in seen:
                seen.add(model_id)
                models.append({"id": model_id, "name": model_id, "provider": key})

    return models


def _extract_models_from_provider(data: dict) -> list[dict]:
    """OpenCode /provider 응답에서 모델 목록 추출.

    응답 형식: { all: Provider[], default: {...}, connected: string[] }
    """
    models: list[dict] = []
    seen: set[str] = set()

    connected = set(data.get("connected", []))
    all_providers = data.get("all", [])

    for p in all_providers:
        if not isinstance(p, dict):
            continue
        provider_id = p.get("id", "")
        # 연결된 provider의 모델만 포함
        if connected and provider_id not in connected:
            continue
        for m in p.get("models", []):
            mid = m.get("id", m.get("modelID", "")) if isinstance(m, dict) else str(m)
            if mid and mid not in seen:
                seen.add(mid)
                models.append({
                    "id": mid,
                    "name": m.get("name", mid) if isinstance(m, dict) else mid,
                    "provider": provider_id,
                })

    return models


@app.get("/api/setup/browse")
async def setup_browse(path: str = Query(None)):
    """디렉토리 브라우저 — 하위 폴더 목록 반환"""
    import platform

    if not path:
        # 기본 경로: 사용자 홈 디렉토리
        if platform.system() == "Windows":
            # Windows: 드라이브 목록 + 홈 디렉토리
            drives = []
            for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
                dp = Path(f"{letter}:\\")
                if dp.exists():
                    drives.append({"name": f"{letter}:\\", "path": f"{letter}:\\"})
            home = Path.home()
            return {
                "current": str(home),
                "parent": str(home.parent) if home.parent != home else None,
                "drives": drives,
                "dirs": await asyncio.to_thread(_list_subdirs, home),
            }
        else:
            home = Path.home()
            return {
                "current": str(home),
                "parent": str(home.parent) if home.parent != home else None,
                "drives": [],
                "dirs": await asyncio.to_thread(_list_subdirs, home),
            }

    target = Path(path)
    if not target.exists() or not target.is_dir():
        raise HTTPException(status_code=400, detail=f"경로가 존재하지 않습니다: {path}")

    parent = str(target.parent) if target.parent != target else None
    return {
        "current": str(target),
        "parent": parent,
        "drives": [],
        "dirs": await asyncio.to_thread(_list_subdirs, target),
    }


def _list_subdirs(directory: Path) -> list[dict]:
    """디렉토리의 하위 폴더 목록 반환"""
    result: list[dict] = []
    try:
        for entry in sorted(directory.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_dir():
                continue
            if entry.name.startswith("."):
                continue
            result.append({"name": entry.name, "path": str(entry)})
    except PermissionError:
        pass
    return result


@app.post("/api/setup/scan")
async def setup_scan(req: SetupScanRequest):
    """소스 디렉토리 1-level 스캔"""
    path = Path(req.path.strip().strip("\"'"))
    if not path.exists():
        raise HTTPException(status_code=400, detail=f"경로가 존재하지 않습니다: {path}")
    if not path.is_dir():
        raise HTTPException(status_code=400, detail=f"디렉토리가 아닙니다: {path}")

    # scan_directory 로직 (scripts/setup.py 에서 포팅)
    folders = await asyncio.to_thread(_scan_directory, path)
    return {"folders": folders}


def _scan_directory(root: Path) -> list[dict]:
    """1단계 깊이 폴더 스캔, 파일 수/용량 반환 (setup.py scan_directory 포팅)"""
    folders: list[dict] = []
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
    except PermissionError:
        return folders

    # 루트 직하 파일 카운트
    root_files = 0
    root_size = 0
    for f in root.iterdir():
        if f.is_file() and f.suffix.lower() in SUPPORTED_EXTENSIONS:
            root_files += 1
            try:
                root_size += f.stat().st_size
            except OSError:
                pass

    if root_files > 0:
        folders.append({
            "name": "(루트 직하 파일)",
            "file_count": root_files,
            "total_size": root_size,
            "is_root": True,
        })

    for entry in entries:
        if not entry.is_dir():
            continue
        if entry.name.startswith("."):
            continue

        file_count = 0
        total_size = 0
        try:
            for f in entry.rglob("*"):
                if f.is_file() and f.suffix.lower() in SUPPORTED_EXTENSIONS:
                    file_count += 1
                    try:
                        total_size += f.stat().st_size
                    except OSError:
                        pass
        except PermissionError:
            pass

        if file_count == 0:
            continue

        folders.append({
            "name": entry.name,
            "file_count": file_count,
            "total_size": total_size,
            "is_root": False,
        })

    return folders


@app.post("/api/setup/save")
async def setup_save(req: SetupSaveRequest):
    """설정 저장 (.env + .ragignore)"""
    # .env 파일 작성 (LLM 설정은 인스톨러에서 이미 저장됨 — 전달된 경우만 덮어쓰기)
    config = {
        "SOURCE_ROOT": req.source_root,
        "COMPANY_NAME": req.company_name,
        "EMBEDDING_MODEL": req.embedding_model,
        "RERANKER_MODEL": req.reranker_model,
    }
    if req.llm_base_url:
        config["LLM_BASE_URL"] = req.llm_base_url
    if req.llm_model:
        config["LLM_MODEL"] = req.llm_model
    if req.classify_llm_base_url:
        config["CLASSIFY_LLM_BASE_URL"] = req.classify_llm_base_url
    if req.classify_llm_model:
        config["CLASSIFY_LLM_MODEL"] = req.classify_llm_model
    if req.decomp_llm_model:
        config["QUERY_DECOMP_MODEL"] = req.decomp_llm_model
    _write_env_file(config)

    # .ragignore 업데이트 (제외 폴더)
    if req.excluded_folders:
        _update_ragignore(req.excluded_folders)

    # 선택된 카테고리에 따라 categorize_final.json 업데이트
    if req.selected_categories is not None and CATEGORIZE_PATH.is_file():
        _apply_category_selection(req.selected_categories)

    return {"success": True}


def _update_ragignore(excluded_folders: list[str]) -> None:
    """.ragignore에 제외 폴더 패턴 추가"""
    ragignore_path = PROJECT_ROOT / ".ragignore"

    existing = ""
    if ragignore_path.is_file():
        existing = ragignore_path.read_text(encoding="utf-8")

    new_entries: list[str] = []
    for folder_name in excluded_folders:
        pattern = f"**/{folder_name}/**"
        if pattern not in existing:
            new_entries.append(pattern)

    if not new_entries:
        return

    if existing and not existing.endswith("\n"):
        existing += "\n"

    block = "\n# setup 제외 카테고리\n"
    block += "\n".join(new_entries) + "\n"

    ragignore_path.write_text(existing + block, encoding="utf-8")


def _apply_category_selection(selected_labels: list[str]) -> None:
    """선택된 카테고리만 INCLUDE, 나머지는 EXCLUDE로 categorize_final.json 업데이트"""
    try:
        with open(CATEGORIZE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return

    files = data.get("files", {})
    selected_set = set(selected_labels)

    for rel_path, info in files.items():
        label = info.get("category_label", "미분류")
        if label in selected_set:
            info["decision"] = "INCLUDE"
        else:
            info["decision"] = "EXCLUDE"

    # Recalculate stats
    include_count = sum(1 for v in files.values() if v.get("decision") != "EXCLUDE")
    exclude_count = sum(1 for v in files.values() if v.get("decision") == "EXCLUDE")
    categories = {}
    for v in files.values():
        label = v.get("category_label", "미분류")
        categories[label] = categories.get(label, 0) + 1

    data["stats"] = {
        "total": len(files),
        "include": include_count,
        "exclude": exclude_count,
        "categories": len(categories),
        "category_distribution": categories,
    }

    with open(CATEGORIZE_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# Categorization API (module-level state)
# ---------------------------------------------------------------------------
_categorize_queue: asyncio.Queue | None = None
_categorize_task: asyncio.Task | None = None


@app.post("/api/setup/test-llm")
async def setup_test_llm(req: SetupTestLlmRequest):
    """LLM 서버 연결 테스트"""
    from src.llm_client import test_connection
    result = await test_connection(req.base_url, req.model)
    if not result["success"]:
        raise HTTPException(status_code=502, detail=result["message"])
    return result


@app.post("/api/setup/categorize")
async def setup_categorize(req: SetupCategorizeRequest):
    """문서 스캔 + 카테고리 분류 시작.

    mode="folder": 폴더 기반 즉시 분류 (동기, 즉시 반환)
    mode="llm": LLM 기반 분류 (백그라운드 + SSE)
    """
    global _categorize_queue, _categorize_task

    path = Path(req.path.strip().strip("\"'"))
    if not path.exists() or not path.is_dir():
        raise HTTPException(status_code=400, detail=f"경로가 존재하지 않습니다: {path}")

    if req.mode == "folder":
        # 폴더 기반 즉시 분류
        result = await asyncio.to_thread(_run_folder_categorization, path)
        return {"success": True, "message": "분류 완료", "mode": "folder", "stats": result.get("stats", {})}

    # LLM 모드
    if _categorize_task is not None and not _categorize_task.done():
        raise HTTPException(status_code=409, detail="분류가 이미 실행 중입니다.")

    # LLM 설정: 요청에서 전달되지 않으면 .env에서 읽기
    llm_url = req.classify_llm_base_url or _parse_env_file().get("CLASSIFY_LLM_BASE_URL") or _parse_env_file().get("LLM_BASE_URL") or "http://localhost:4096"
    llm_model = req.classify_llm_model or _parse_env_file().get("CLASSIFY_LLM_MODEL") or _parse_env_file().get("LLM_MODEL")
    if not llm_model:
        raise HTTPException(status_code=400, detail="LLM 모드에는 모델 설정이 필요합니다. 인스톨러에서 LLM을 먼저 설정하세요.")

    _categorize_queue = asyncio.Queue()
    _categorize_task = asyncio.create_task(
        _run_categorization(path, llm_url, llm_model)
    )

    return {"success": True, "message": "분류 시작", "mode": "llm"}


def _run_folder_categorization(source_path: Path) -> dict:
    """폴더 기반 즉시 분류 — 상위 폴더명을 카테고리로, 파일명 휴리스틱으로 필터링."""
    from src.scanner import scan_documents
    from src.config import RAGIGNORE_PATH
    from datetime import datetime, timezone

    scanned = scan_documents(source_path, RAGIGNORE_PATH)

    # EXCLUDE 패턴: 임시파일, 빈 파일, 템플릿 등
    _EXCLUDE_PATTERNS = {"~$", "template", "양식", "blank", "sample", "example", "사본"}

    results: dict[str, dict] = {}
    for entry in scanned:
        rel = entry["rel_path"]  # POSIX: "폴더/파일.pdf"
        parts = rel.split("/")

        # 카테고리: 1단계 상위 폴더명, 루트 직하면 "일반"
        category = parts[0] if len(parts) > 1 else "일반"

        # INCLUDE/EXCLUDE 판정
        filename = parts[-1].lower()
        decision = "INCLUDE"
        reason = ""

        # 0바이트 파일
        abs_path = entry.get("abs_path")
        if abs_path:
            try:
                if Path(abs_path).stat().st_size == 0:
                    decision = "EXCLUDE"
                    reason = "빈 파일"
            except OSError:
                pass

        # 패턴 매칭
        if decision == "INCLUDE":
            for pat in _EXCLUDE_PATTERNS:
                if pat in filename:
                    decision = "EXCLUDE"
                    reason = f"파일명 패턴: {pat}"
                    break

        results[rel] = {
            "category_label": category,
            "decision": decision,
            "reason": reason,
        }

    # 통계
    include_count = sum(1 for v in results.values() if v["decision"] != "EXCLUDE")
    exclude_count = sum(1 for v in results.values() if v["decision"] == "EXCLUDE")
    categories: dict[str, int] = {}
    for v in results.values():
        label = v["category_label"]
        categories[label] = categories.get(label, 0) + 1

    output = {
        "version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "mode": "folder",
        "stats": {
            "total": len(results),
            "include": include_count,
            "exclude": exclude_count,
            "categories": len(categories),
            "category_distribution": categories,
        },
        "files": results,
    }

    # 저장
    CATEGORIZE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(CATEGORIZE_PATH, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    logger.info("폴더 기반 분류 완료: %d 파일 (%d 포함, %d 제외)", len(results), include_count, exclude_count)
    return output


async def _run_categorization(source_path: Path, llm_url: str, llm_model: str):
    """백그라운드 LLM 분류 작업"""
    from src.scanner import scan_documents
    from src.categorizer import DocumentCategorizer
    from src.config import RAGIGNORE_PATH

    try:
        # 1. Scan
        await _categorize_queue.put({
            "event": "progress",
            "data": {"phase": "scan", "percent": 5, "message": "파일 스캔 중..."},
        })

        scanned = await asyncio.to_thread(scan_documents, source_path, RAGIGNORE_PATH)

        await _categorize_queue.put({
            "event": "progress",
            "data": {"phase": "scan", "percent": 15, "message": f"스캔 완료: {len(scanned)}개 파일"},
        })

        if not scanned:
            await _categorize_queue.put({
                "event": "error",
                "data": {"message": "지원되는 문서 파일이 없습니다."},
            })
            await _categorize_queue.put(None)
            return

        # 2. Load cache
        cache = DocumentCategorizer.load_cache(CATEGORIZE_PATH)

        # 3. Categorize + Filter
        categorizer = DocumentCategorizer(
            llm_base_url=llm_url,
            llm_model=llm_model,
            batch_size=CATEGORIZE_BATCH_SIZE,
        )

        async for event in categorizer.categorize_and_filter(scanned, cache):
            if event["type"] == "progress":
                phase = event["phase"]
                current = event["current"]
                total = event["total"]

                if phase == "categorize":
                    pct = 15 + int((current / max(total, 1)) * 55)  # 15~70%
                else:  # filter
                    pct = 70 + int((current / max(total, 1)) * 25)  # 70~95%

                await _categorize_queue.put({
                    "event": "progress",
                    "data": {"phase": phase, "percent": pct, "message": event["message"]},
                })

            elif event["type"] == "done":
                # Save results
                results = event["results"]
                DocumentCategorizer.save_results(results, CATEGORIZE_PATH)

                await _categorize_queue.put({
                    "event": "progress",
                    "data": {"phase": "save", "percent": 100, "message": "분류 결과 저장 완료"},
                })
                await _categorize_queue.put({
                    "event": "done",
                    "data": results.get("stats", {}),
                })

            elif event["type"] == "error":
                await _categorize_queue.put({
                    "event": "error",
                    "data": {"message": event["message"]},
                })

    except Exception as e:
        logger.error("분류 작업 실패: %s", e)
        await _categorize_queue.put({
            "event": "error",
            "data": {"message": f"분류 실패: {e}"},
        })

    # sentinel
    await _categorize_queue.put(None)


@app.get("/api/setup/categorize/stream")
async def setup_categorize_stream():
    """분류 진행 SSE 스트림"""
    if _categorize_queue is None:
        raise HTTPException(status_code=404, detail="활성화된 분류 작업이 없습니다.")

    async def event_generator():
        while True:
            item = await _categorize_queue.get()
            if item is None:
                break
            yield {
                "event": item["event"],
                "data": json.dumps(item["data"], ensure_ascii=False),
            }

    return EventSourceResponse(event_generator())


@app.get("/api/setup/categorize/result")
async def setup_categorize_result():
    """분류 결과 조회"""
    if not CATEGORIZE_PATH.is_file():
        raise HTTPException(status_code=404, detail="분류 결과가 없습니다.")

    with open(CATEGORIZE_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data


@app.put("/api/setup/categorize/result")
async def setup_categorize_result_update(updates: dict):
    """분류 결과 수정 (사용자가 카테고리/결정을 변경)

    Body: {"files": {"rel_path": {"category_label": "...", "decision": "INCLUDE|EXCLUDE"}, ...}}
    """
    if not CATEGORIZE_PATH.is_file():
        raise HTTPException(status_code=404, detail="분류 결과가 없습니다.")

    with open(CATEGORIZE_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)

    file_updates = updates.get("files", {})
    for rel_path, changes in file_updates.items():
        if rel_path in data.get("files", {}):
            data["files"][rel_path].update(changes)

    # Recalculate stats
    files = data.get("files", {})
    include_count = sum(1 for v in files.values() if v.get("decision") != "EXCLUDE")
    exclude_count = sum(1 for v in files.values() if v.get("decision") == "EXCLUDE")
    categories = {}
    for v in files.values():
        label = v.get("category_label", "미분류")
        categories[label] = categories.get(label, 0) + 1

    data["stats"] = {
        "total": len(files),
        "include": include_count,
        "exclude": exclude_count,
        "categories": len(categories),
        "category_distribution": categories,
    }

    with open(CATEGORIZE_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    return {"success": True, "stats": data["stats"]}


# ---------------------------------------------------------------------------
# Admin API Endpoints
# ---------------------------------------------------------------------------

@app.get("/api/admin/status")
async def admin_status():
    """인덱스 상태 조회"""
    from src.config import MANIFEST_PATH, CHROMA_DIR

    # manifest에서 doc_count
    doc_count = 0
    last_build: str | None = None
    if MANIFEST_PATH.is_file():
        try:
            with open(MANIFEST_PATH, encoding="utf-8") as f:
                manifest_data = json.load(f)
            files = manifest_data.get("files", {})
            doc_count = len(files)
            # 가장 최근 indexed_at 찾기
            latest_ts = None
            for entry in files.values():
                ts = entry.get("indexed_at")
                if ts and (latest_ts is None or ts > latest_ts):
                    latest_ts = ts
            last_build = latest_ts
        except Exception:
            pass

    # chroma에서 chunk_count
    chunk_count = 0
    if _pipeline is not None:
        try:
            chunk_count = _pipeline.retriever.collection.count()
        except Exception:
            pass
    elif CHROMA_DIR.is_dir() and any(CHROMA_DIR.iterdir()):
        try:
            import chromadb
            client = chromadb.PersistentClient(path=str(CHROMA_DIR))
            collection = client.get_collection("documents")
            chunk_count = collection.count()
        except Exception:
            pass

    # index 디렉토리 크기
    index_size_mb = 0.0
    from src.config import INDEX_DIR
    if INDEX_DIR.is_dir():
        total_bytes = 0
        try:
            for f in INDEX_DIR.rglob("*"):
                if f.is_file():
                    try:
                        total_bytes += f.stat().st_size
                    except OSError:
                        pass
        except Exception:
            pass
        index_size_mb = round(total_bytes / (1024 * 1024), 1)

    env_vars = _parse_env_file()
    return {
        "chunk_count": chunk_count,
        "doc_count": doc_count,
        "last_build": last_build,
        "index_size_mb": index_size_mb,
        "source_root": env_vars.get("SOURCE_ROOT", ""),
    }


@app.get("/api/admin/settings")
async def admin_settings():
    """현재 설정 값 조회"""
    env_vars = _parse_env_file()
    return {
        "source_root": env_vars.get("SOURCE_ROOT", ""),
        "company_name": env_vars.get("COMPANY_NAME", "사내"),
        "llm_base_url": env_vars.get("LLM_BASE_URL", "http://localhost:4096"),
        "llm_model": env_vars.get("LLM_MODEL", "gpt-5.2"),
        "classify_llm_base_url": env_vars.get("CLASSIFY_LLM_BASE_URL", env_vars.get("LLM_BASE_URL", "http://localhost:4096")),
        "classify_llm_model": env_vars.get("CLASSIFY_LLM_MODEL", env_vars.get("LLM_MODEL", "gpt-5.2")),
        "decomp_llm_model": env_vars.get("QUERY_DECOMP_MODEL", env_vars.get("LLM_MODEL", "gpt-5.2")),
        "embedding_model": env_vars.get("EMBEDDING_MODEL", ""),
        "reranker_model": env_vars.get("RERANKER_MODEL", ""),
    }


@app.put("/api/admin/settings")
async def admin_settings_update(req: AdminSettingsUpdate):
    """설정 값 업데이트"""
    updates: dict[str, str] = {}
    if req.company_name is not None:
        updates["COMPANY_NAME"] = req.company_name
    if req.llm_base_url is not None:
        updates["LLM_BASE_URL"] = req.llm_base_url
    if req.llm_model is not None:
        updates["LLM_MODEL"] = req.llm_model
    if req.classify_llm_base_url is not None:
        updates["CLASSIFY_LLM_BASE_URL"] = req.classify_llm_base_url
    if req.classify_llm_model is not None:
        updates["CLASSIFY_LLM_MODEL"] = req.classify_llm_model
    if req.decomp_llm_model is not None:
        updates["QUERY_DECOMP_MODEL"] = req.decomp_llm_model
    if req.embedding_model is not None:
        updates["EMBEDDING_MODEL"] = req.embedding_model
    if req.reranker_model is not None:
        updates["RERANKER_MODEL"] = req.reranker_model
    if req.source_root is not None:
        updates["SOURCE_ROOT"] = req.source_root

    if not updates:
        raise HTTPException(status_code=400, detail="업데이트할 설정이 없습니다.")

    _write_env_file(updates)
    return {"success": True}


# ---------------------------------------------------------------------------
# Indexing process state (module-level)
# ---------------------------------------------------------------------------
_index_process: subprocess.Popen | None = None
_index_log_queue: asyncio.Queue | None = None
_index_task: asyncio.Task | None = None


@app.get("/api/admin/reindex/status")
async def admin_reindex_status():
    """인덱싱 진행 여부 확인"""
    running = _index_process is not None and _index_process.poll() is None
    return {"indexing": running}


@app.post("/api/admin/reindex")
async def admin_reindex(req: ReindexRequest):
    """인덱싱 시작 (백그라운드 subprocess)"""
    global _index_process, _index_log_queue, _index_task

    if _index_process is not None and _index_process.poll() is None:
        raise HTTPException(status_code=409, detail="인덱싱이 이미 실행 중입니다.")

    # build_index.py를 subprocess로 실행
    cmd = [sys.executable, "-u", str(PROJECT_ROOT / "scripts" / "build_index.py")]
    if req.full:
        cmd.append("--full")

    _index_log_queue = asyncio.Queue()

    _index_process = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        cwd=str(PROJECT_ROOT),
        env={**os.environ},
        bufsize=1,
        encoding="utf-8",
        errors="replace",
    )

    # 비동기 모니터링 태스크 시작
    _index_task = asyncio.create_task(_monitor_index_process())

    return {"success": True, "message": "인덱싱 시작"}


async def _monitor_index_process():
    """subprocess stdout에서 ##PROGRESS## 라인을 파싱하여 SSE로 전달"""
    global _index_process

    if _index_process is None or _index_process.stdout is None:
        return

    start_time = time.time()
    queue = _index_log_queue

    # 상세 로그는 파일로 기록 (build_index.py가 자체 로그 파일 사용)
    PROGRESS_PREFIX = "##PROGRESS##"

    def _readline_blocking():
        try:
            return _index_process.stdout.readline()
        except Exception:
            return ""

    while True:
        line = await asyncio.to_thread(_readline_blocking)
        if not line:
            break
        line = line.rstrip()
        if not line:
            continue

        if line.startswith(PROGRESS_PREFIX):
            # 구조화된 진행 상태 파싱
            try:
                payload = json.loads(line[len(PROGRESS_PREFIX):])
                step = payload.get("step", "")
                current = payload.get("current", 0)
                total = payload.get("total", 0)
                message = payload.get("message", "")
                if queue is not None:
                    await queue.put({
                        "event": "progress",
                        "data": {
                            "step": step,
                            "current": current,
                            "total": total,
                            "message": message,
                        },
                    })
            except json.JSONDecodeError:
                pass
        # 기타 stdout 라인은 무시 (상세 로그는 build.log에 기록됨)

    elapsed = round(time.time() - start_time, 1)
    returncode = _index_process.wait()

    if queue is not None:
        if returncode == 0:
            await queue.put({
                "event": "done",
                "data": {"success": True, "elapsed": elapsed,
                         "message": f"인덱싱 완료 ({elapsed}초)"},
            })
        else:
            await queue.put({
                "event": "error",
                "data": {"message": f"인덱싱 실패 (exit code: {returncode})"},
            })
        await queue.put(None)


@app.get("/api/admin/reindex/stream")
async def admin_reindex_stream():
    """인덱싱 진행 SSE 스트림"""
    if _index_log_queue is None:
        raise HTTPException(status_code=404, detail="활성화된 인덱싱 작업이 없습니다.")

    async def event_generator():
        while True:
            item = await _index_log_queue.get()
            if item is None:
                break
            event_name = item["event"]
            yield {
                "event": event_name,
                "data": json.dumps(item["data"], ensure_ascii=False),
            }

    return EventSourceResponse(event_generator())


@app.post("/api/admin/reindex/cancel")
async def admin_reindex_cancel():
    """인덱싱 취소 — subprocess 종료"""
    global _index_process

    if _index_process is None or _index_process.poll() is not None:
        return {"success": False, "message": "실행 중인 인덱싱이 없습니다."}

    logger.info("인덱싱 취소 요청")
    try:
        _index_process.terminate()
        try:
            _index_process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _index_process.kill()
            _index_process.wait(timeout=3)
    except Exception as e:
        logger.warning(f"인덱싱 프로세스 종료 실패: {e}")

    if _index_log_queue is not None:
        await _index_log_queue.put({
            "event": "error",
            "data": {"message": "사용자에 의해 인덱싱이 취소되었습니다."},
        })
        await _index_log_queue.put(None)

    return {"success": True, "message": "인덱싱이 취소되었습니다."}


@app.post("/api/admin/clear-index")
async def admin_clear_index():
    """인덱싱 데이터 전체 삭제 — pipeline 언로드 후 index 디렉토리 정리"""
    global _pipeline
    import shutil
    from src.config import INDEX_DIR, CHROMA_DIR, BM25_PATH, MANIFEST_PATH

    # Pipeline 언로드
    if _pipeline is not None:
        try:
            _pipeline.event_bus.stop()
        except Exception:
            pass
        _pipeline = None
        try:
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass
        import gc
        gc.collect()

    # 인덱스 파일 삭제
    removed = []
    for target in [CHROMA_DIR, INDEX_DIR / "_build", INDEX_DIR / "_pending"]:
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
            removed.append(str(target))
    for target in [BM25_PATH, MANIFEST_PATH]:
        if target.is_file():
            target.unlink()
            removed.append(str(target))

    logger.info("인덱스 데이터 삭제 완료: %s", removed)
    return {"success": True, "message": "인덱스 데이터가 삭제되었습니다."}


@app.post("/api/admin/shutdown")
async def admin_shutdown():
    """서버 종료"""
    import signal

    logger.info("서버 종료 요청 수신")

    async def _delayed_shutdown():
        await asyncio.sleep(0.5)
        os.kill(os.getpid(), signal.SIGTERM)

    asyncio.create_task(_delayed_shutdown())
    return {"success": True, "message": "서버를 종료합니다."}


@app.post("/api/admin/unload")
async def admin_unload():
    """RAG Pipeline 및 GPU 모델 언로드"""
    global _pipeline

    if _pipeline is None:
        return {"success": True, "message": "이미 언로드 상태입니다."}

    try:
        _pipeline.event_bus.stop()
    except Exception:
        pass

    # 모델 참조 해제
    _pipeline = None

    # GPU 메모리 해제
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
            logger.info("GPU 메모리 해제 완료")
    except Exception:
        pass

    import gc
    gc.collect()

    logger.info("Pipeline 언로드 완료")
    return {"success": True, "message": "Pipeline 및 모델이 언로드되었습니다."}


@app.post("/api/admin/reload")
async def admin_reload():
    """RAG Pipeline 재로드 (인덱싱 완료 후 사용)"""
    global _pipeline

    # .env 재로드 — setup에서 새로 작성된 설정을 반영
    _reload_config()

    if not _is_configured():
        raise HTTPException(status_code=400, detail="설정이 완료되지 않았습니다.")
    if not _is_indexed():
        raise HTTPException(status_code=400, detail="인덱스가 없습니다.")

    # 기존 pipeline 정리
    if _pipeline is not None:
        try:
            _pipeline.event_bus.stop()
        except Exception:
            pass
        _pipeline = None

    try:
        from src.pipeline import RAGPipeline
        _pipeline = RAGPipeline()
        logger.info("RAG Pipeline 재로드 완료")
        return {"success": True}
    except Exception as e:
        logger.error("RAG Pipeline 재로드 실패: %s", e)
        raise HTTPException(status_code=500, detail=f"Pipeline 재로드 실패: {e}")


# ---------------------------------------------------------------------------
# Chat/Query Endpoints (기존 로직 유지, pipeline guard 추가)
# ---------------------------------------------------------------------------


@app.post("/api/sessions", response_model=SessionResponse)
async def create_session():
    """OpenCode 세션 생성"""
    _require_pipeline()
    try:
        sid = await asyncio.to_thread(_pipeline.create_session)
        return SessionResponse(session_id=sid)
    except Exception as e:
        logger.error("세션 생성 실패: %s", e)
        raise HTTPException(status_code=502, detail=str(e))

@app.delete("/api/sessions/{session_id}", status_code=204)
async def delete_session(session_id: str):
    """OpenCode 세션 삭제 (fire-and-forget)"""
    _require_pipeline()
    try:
        await asyncio.to_thread(_pipeline.delete_session, session_id)
    except Exception as e:
        logger.warning("세션 삭제 실패 (무시): %s", e)
    _pipeline.event_bus.unsubscribe(session_id)



@app.post("/api/query", response_model=QueryResponse)
async def query(req: QueryRequest):
    """RAG 질의"""
    _require_pipeline()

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
        debug=result.get("debug"),
    )


@app.post("/api/query/instant", response_model=QueryResponse)
async def query_instant(req: QueryRequest):
    """단발성 RAG 질의: 세션 생성 → 질의 → 세션 삭제를 자동 수행.

    request body의 session_id는 무시됩니다.
    """
    _require_pipeline()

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
        debug=result.get("debug"),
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
    _require_pipeline()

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
    _require_pipeline()

    if not req.question.strip():
        raise HTTPException(status_code=400, detail="question is empty")

    from src.config import (
        RETRIEVAL_TOP_K, RERANK_TOP_K, CONTEXT_WINDOW,
        RERANK_ADAPTIVE, RERANK_MIN_K, RERANK_MAX_K,
        RERANK_SCORE_THRESHOLD, RERANK_GAP_THRESHOLD,
    )

    top_k = req.top_k or RETRIEVAL_TOP_K
    rerank_top_k = req.rerank_top_k or RERANK_TOP_K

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
        # setup 모드에서도 서버 자체는 OK, pipeline은 미준비 상태로 반환
        return HealthResponse(status="setup", chunks=0)

    chunk_count = 0
    try:
        chunk_count = _pipeline.retriever.collection.count()
    except Exception:
        pass

    return HealthResponse(status="ok", chunks=chunk_count, pipeline_ready=True)


# ---------------------------------------------------------------------------
# Static files (SPA) + Dynamic routing
# ---------------------------------------------------------------------------

_static_dir = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=str(_static_dir)), name="static")


@app.get("/")
async def index():
    """설정 여부에 따라 setup.html / index.html 분기"""
    if not _is_configured():
        setup_html = _static_dir / "setup.html"
        if setup_html.is_file():
            return FileResponse(str(setup_html))
    return FileResponse(str(_static_dir / "index.html"))


@app.get("/setup.html")
@app.get("/setup")
async def setup_page():
    """초기 설정 페이지 직접 접근"""
    return FileResponse(str(_static_dir / "setup.html"))
