import os
import json
from pathlib import Path
from dotenv import load_dotenv

# 프로젝트 루트
PROJECT_ROOT = Path(__file__).parent.parent

# .env 파일 로딩
load_dotenv(PROJECT_ROOT / ".env")

# === 회사/배포 설정 (generic) ===
COMPANY_NAME = os.environ.get("COMPANY_NAME", "사내")

# 소스 문서 경로 (필수: 환경변수 또는 setup.py로 설정)
SOURCE_ROOT = Path(os.environ.get("SOURCE_ROOT", str(PROJECT_ROOT / "source")))

# 모델 (로컬 경로 우선, 없으면 HuggingFace Hub)
MODELS_DIR = PROJECT_ROOT / "models"
EMBEDDING_MODEL = os.environ.get("EMBEDDING_MODEL", str(MODELS_DIR / "BGE-m3-ko"))
RERANKER_MODEL = os.environ.get("RERANKER_MODEL", str(MODELS_DIR / "bge-reranker-v2-m3-ko"))

# Chunking
CHUNK_SIZE = int(os.environ.get("CHUNK_SIZE", "2400"))
CHUNK_OVERLAP = int(os.environ.get("CHUNK_OVERLAP", "200"))

# 인덱스 저장 경로
INDEX_DIR = Path(os.environ.get("INDEX_DIR", str(PROJECT_ROOT / "index")))
CHROMA_DIR = INDEX_DIR / "chroma"
BM25_PATH = INDEX_DIR / "bm25.pkl"

# 무중단 증분 인덱싱용 Shadow/Pending 경로
INDEX_BUILD_DIR   = INDEX_DIR / "_build"
INDEX_PENDING_DIR = INDEX_DIR / "_pending"

# 매니페스트 / 스캐너
MANIFEST_PATH = INDEX_DIR / "manifest.json"
RAGIGNORE_PATH = PROJECT_ROOT / ".ragignore"
CATEGORIZE_PATH = INDEX_DIR / "categorize_final.json"

# 동의어 사전 (쿼리 확장용)
SYNONYMS_PATH = Path(os.environ.get("SYNONYMS_PATH", str(PROJECT_ROOT / "config" / "synonyms.json")))

# Retrieval
RETRIEVAL_TOP_K = int(os.environ.get("RETRIEVAL_TOP_K", "20"))
RERANK_TOP_K = int(os.environ.get("RERANK_TOP_K", "7"))
RRF_K = int(os.environ.get("RRF_K", "60"))
CONTEXT_WINDOW = int(os.environ.get("CONTEXT_WINDOW", "1"))

# Adaptive Reranking
RERANK_ADAPTIVE = os.environ.get("RERANK_ADAPTIVE", "1") == "1"
RERANK_MIN_K = int(os.environ.get("RERANK_MIN_K", "5"))
RERANK_MAX_K = int(os.environ.get("RERANK_MAX_K", "15"))
RERANK_SCORE_THRESHOLD = float(os.environ.get("RERANK_SCORE_THRESHOLD", "0.2"))
RERANK_GAP_THRESHOLD = float(os.environ.get("RERANK_GAP_THRESHOLD", "0.08"))

# LLM (OpenCode server)
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "http://localhost:4096")
LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "openai")
LLM_MODEL = os.environ.get("LLM_MODEL", "gpt-5.2")

# Query Decomposition
QUERY_DECOMPOSITION = os.environ.get("QUERY_DECOMPOSITION", "0") == "1"
QUERY_DECOMP_MAX_QUERIES = int(os.environ.get("QUERY_DECOMP_MAX_QUERIES", "5"))
QUERY_DECOMP_MODEL = os.environ.get("QUERY_DECOMP_MODEL", LLM_MODEL)

# === OpenCode Payload 옵션 ===
# temperature (0.0~2.0, 빈 문자열이면 미설정 → 서버 기본값 사용)
LLM_TEMPERATURE = os.environ.get("LLM_TEMPERATURE", "")
# effort: "low" | "medium" | "high" (빈 문자열이면 미설정)
LLM_EFFORT = os.environ.get("LLM_EFFORT", "")
# OpenCode 에이전트 tool 전체 비활성화 (RAG 추론 전용 → ~14,800 input 토큰 절약)
OPENCODE_TOOLS = {
    "read": False, "write": False, "edit": False, "multiedit": False,
    "bash": False, "glob": False, "grep": False, "webfetch": False,
    "task": False, "skill": False, "todoread": False, "todowrite": False,
}

def get_opencode_extra_params() -> dict:
    """temperature, effort 등 추가 payload 파라미터 반환."""
    params = {}
    if LLM_TEMPERATURE:
        params["temperature"] = float(LLM_TEMPERATURE)
    if LLM_EFFORT:
        params["effort"] = LLM_EFFORT
    return params

# Web UI
APP_TITLE = os.environ.get("APP_TITLE", "RAG Q&A")
WEB_HOST = os.environ.get("WEB_HOST", "0.0.0.0")
WEB_PORT = int(os.environ.get("WEB_PORT", "7860"))

# === 인덱싱 최적화 설정 ===
EMBEDDING_BATCH_SIZE = int(os.environ.get("EMBEDDING_BATCH_SIZE", "8"))
OCR_WORKERS = int(os.environ.get("OCR_WORKERS", "4"))

# Categorization (LLM 기반 문서 분류)
CLASSIFY_LLM_BASE_URL = os.environ.get("CLASSIFY_LLM_BASE_URL", LLM_BASE_URL)
CLASSIFY_LLM_MODEL = os.environ.get("CLASSIFY_LLM_MODEL", LLM_MODEL)
CATEGORIZE_BATCH_SIZE = int(os.environ.get("CATEGORIZE_BATCH_SIZE", "30"))
