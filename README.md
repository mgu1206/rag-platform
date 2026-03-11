# RAG Platform

로컬 문서 기반 RAG(Retrieval-Augmented Generation) 시스템. 사내 문서를 임베딩하고, 자연어 질문에 출처와 함께 답변합니다.

## 특징

- **하이브리드 검색**: Dense (BGE-M3-ko) + Sparse (BM25) + RRF 결합
- **Query Decomposition**: LLM이 질문을 3~5개 서브쿼리로 분해하여 다각적 검색 (커버리지 3~4배 향상)
- **Adaptive Reranking**: Cross-Encoder 재정렬 후 점수 분포 기반 동적 청크 선택
- **증분 인덱싱**: 변경된 파일만 추출/임베딩 (전체 재빌드 불필요)
- **멀티턴 대화**: 세션 기반 대화 맥락 유지
- **웹 UI**: FastAPI + SSE 스트리밍
- **다양한 문서 지원**: PDF, DOCX, PPTX, XLSX, Markdown
- **원클릭 설치**: Electron 기반 setup.exe (Python/Node.js 자동 설치 포함)
- **시스템 트레이**: 트레이 아이콘으로 서버 시작/종료/상태 관리

## 요구사항

setup.exe 사용 시 Python과 Node.js가 자동 설치되므로 별도 설치 불필요합니다.

수동 설치 시:
- Python 3.11+
- Node.js 20+ (OpenCode LLM 서버용)
- NVIDIA GPU (6GB+ VRAM 권장) 또는 AMD Radeon (DirectML) 또는 CPU
- CUDA 12.x (NVIDIA GPU 사용 시)

## 설치

### Windows (setup.exe)

```bash
# 빌드
scripts\build_setup.bat

# 실행
dist\RAG Platform Setup 1.0.0.exe
```

setup.exe가 다음을 자동 수행합니다:
1. Python 3.13 설치 (미설치 시 자동 다운로드/설치)
2. Node.js 22 설치 (미설치 시 자동 다운로드/설치)
3. 파일 복사 → 가상환경 생성 → GPU 감지 → PyTorch 설치
4. Python 의존성 + npm 패키지 설치
5. OpenCode LLM 인증 + 모델 선택
6. 트레이 앱 등록 + 서버 시작 확인

### 오프라인 설치

```bash
# 오프라인 번들 빌드 (Python/Node.js 인스톨러 + wheels + node_modules 포함)
scripts\build_offline.bat

# dist\offline\ 폴더를 USB 등으로 복사 후 setup.exe 실행
```

### 수동 설치

```bash
# 1. 가상환경 생성
python -m venv .venv
.venv\Scripts\activate  # Windows
# source .venv/bin/activate  # Linux/macOS

# 2. Python 의존성 설치
pip install -r requirements.txt

# 3. OpenCode LLM 서버 설치
npm install

# 4. OpenCode 인증
npx opencode auth login

# 5. 서버 시작 → 웹 설정 마법사로 초기 설정
python run_web.py
```

## 인덱싱

```bash
# 전체 빌드 (최초)
python scripts/build_index.py --full

# 증분 빌드 (변경 파일만)
python scripts/build_index.py

# Phase 별 실행
python scripts/build_index.py --phase 1   # 텍스트 추출만
python scripts/build_index.py --phase 2   # 임베딩만
```

웹 관리자 패널에서도 인덱싱 실행 가능 (SSE 진행률 표시).

## 실행

```bash
# 서버 시작 (OpenCode + RAG Platform)
python run_web.py
# → http://localhost:7860

# Windows: setup.exe 설치 후
# 시스템 트레이 아이콘 → 서버 시작
# 또는 바탕화면 'RAG Platform' 바로가기 사용
```

## CLI 질의

```bash
python scripts/query.py "검색할 질문"
```

## 설정

모든 설정은 환경변수 또는 `.env` 파일로 관리합니다. 웹 설정 마법사(`/setup`)에서도 설정 가능합니다.

| 환경변수 | 기본값 | 설명 |
|---------|--------|------|
| `SOURCE_ROOT` | `./source` | 소스 문서 경로 |
| `COMPANY_NAME` | `사내` | 프롬프트에 사용할 회사명 |
| `LLM_BASE_URL` | `http://localhost:4096` | LLM 서버 URL |
| `LLM_PROVIDER` | `openai` | LLM 제공자 |
| `LLM_MODEL` | `gpt-5.2` | 질의용 LLM 모델명 |
| `CLASSIFY_LLM_MODEL` | `gpt-5.2` | 질문 분류용 LLM 모델명 |
| `QUERY_DECOMP_MODEL` | `gpt-5.2` | 쿼리 분해용 LLM 모델명 |
| `EMBEDDING_MODEL` | `./models/BGE-m3-ko` | 임베딩 모델 경로 또는 HF 모델명 |
| `RERANKER_MODEL` | `./models/bge-reranker-v2-m3-ko` | 리랭커 모델 경로 또는 HF 모델명 |
| `CHUNK_SIZE` | `2400` | 청크 최대 문자 수 |
| `CHUNK_OVERLAP` | `200` | 청크 오버랩 문자 수 |
| `RETRIEVAL_TOP_K` | `20` | 초기 검색 결과 수 |
| `RERANK_TOP_K` | `7` | 고정 리랭킹 top-k |
| `RERANK_ADAPTIVE` | `1` | 적응형 리랭킹 활성화 (`0`=고정) |
| `RERANK_MIN_K` | `5` | 적응형 최소 청크 수 |
| `RERANK_MAX_K` | `15` | 적응형 최대 청크 수 |
| `RERANK_SCORE_THRESHOLD` | `0.2` | 리랭킹 최소 점수 |
| `RERANK_GAP_THRESHOLD` | `0.08` | 점수 급락 감지 임계값 |
| `CONTEXT_WINDOW` | `1` | 인접 청크 확장 범위 (±N) |
| `QUERY_DECOMPOSITION` | `1` | 쿼리 분해 활성화 (`0`=비활성화) |
| `QUERY_DECOMP_MAX_QUERIES` | `5` | 최대 서브쿼리 수 |
| `WEB_PORT` | `7860` | 웹 서버 포트 |
| `APP_TITLE` | `RAG Q&A` | 웹 UI 제목 |

## 도메인 동의어

`config/synonyms.json`에 한영 동의어 사전을 정의하면 BM25 쿼리 확장에 사용됩니다.

```json
{
  "설계": "design",
  "검증": "verification",
  "위험분석": "risk analysis"
}
```

배포 도메인에 맞게 자유롭게 수정하세요.

## 카테고리 필터링

`.ragignore` 파일로 인덱싱에서 제외할 패턴을 지정합니다 (gitignore 문법).

```
# 백업/임시 폴더 제외
**/backup/**
**/temp/**

# 특정 카테고리 제외
**/datasheet/**
```

웹 설정 마법사에서 카테고리를 제외하면 자동으로 `.ragignore`에 추가됩니다.

## 프로젝트 구조

```
├── run_web.py              # 웹 서버 진입점
├── requirements.txt        # Python 의존성
├── package.json            # OpenCode LLM 서버 (npm)
├── .env                    # 환경 설정 (설정 마법사가 생성)
├── .ragignore              # 인덱싱 제외 패턴
├── config/
│   └── synonyms.json       # 도메인 동의어 사전
├── src/
│   ├── config.py           # 설정 상수
│   ├── loader.py           # 문서 텍스트 추출 (PDF, DOCX, PPTX, XLSX, MD)
│   ├── chunker.py          # 섹션 → 토큰 2단계 청킹
│   ├── scanner.py          # 소스 디렉토리 스캔 + 카테고리 분류
│   ├── indexer.py          # Chroma + BM25 인덱싱
│   ├── manifest.py         # 증분 인덱싱용 매니페스트 관리
│   ├── retriever.py        # 하이브리드 검색 (Dense + BM25 + RRF)
│   ├── reranker.py         # Cross-Encoder 리랭킹 (고정/적응형)
│   ├── query_decomposer.py # LLM 기반 쿼리 분해
│   ├── generator.py        # LLM 프롬프트 + 응답 생성
│   ├── pipeline.py         # RAG 파이프라인 오케스트레이션
│   └── event_bus.py        # 백그라운드 이벤트 브로드캐스터
├── web/
│   ├── server.py           # FastAPI 서버 + SSE 스트리밍
│   └── static/             # 프론트엔드 (HTML/CSS/JS)
├── scripts/
│   ├── build_index.py      # 인덱싱 실행
│   ├── build_setup.bat     # setup.exe 빌드
│   ├── build_offline.bat   # 오프라인 설치파일 빌드
│   ├── setup.py            # CLI 설정 위자드
│   ├── query.py            # CLI 질의
│   ├── check_index.py      # 인덱스 상태 확인
│   ├── setup-app/          # Electron 설치 앱 (setup.exe)
│   └── electron/           # Electron 트레이 앱
└── models/                 # 임베딩/리랭커 모델 (로컬)
```

## 라이선스

MIT
