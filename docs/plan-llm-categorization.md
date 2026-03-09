# RAG Platform — LLM 기반 문서 카테고리 분류 도입 계획

## 1. 배경

현재 rag-platform의 카테고리 분류는 **폴더명 = 카테고리**로 단순 처리됨.
xcath-rag에서는 LLM을 활용한 3단계 자동 분류(메인 카테고리 → 서브 카테고리 → 필터링)를 수행 중.
이 기능을 rag-platform에 이식하여 범용 RAG 플랫폼으로서의 분류 품질을 확보한다.

---

## 2. 현재 vs 목표

| 항목 | 현재 (rag-platform) | 목표 |
|------|---------------------|------|
| 카테고리 추출 | 최상위 폴더명 사용 | LLM이 파일 경로 기반으로 자동 분류 |
| 서브 카테고리 | 없음 | LLM이 기술 도메인 분류 (선택적) |
| 문서 필터링 | `.ragignore`만 사용 | 규칙 1차 + LLM 2차 필터링 |
| 분류 결과 저장 | 없음 | `index/categorize_final.json` |
| 분류 결과 캐싱 | 없음 | 이미 분류된 파일은 재분류 스킵 |
| 위자드 순서 | 경로 → 카테고리 → LLM → 임베딩 → 인덱싱 | 경로 → LLM설정 → 임베딩모델 → 스캔+분류 → 인덱싱 |

---

## 3. 설계

### 3.1 위자드 단계 재구성

```
[현재]                          [변경 후]
Step 1: 문서 경로 + 스캔       Step 1: 문서 경로 선택 (폴더 브라우저)
Step 2: 카테고리 선택           Step 2: LLM 서버 설정
Step 3: LLM 설정               Step 3: 임베딩 모델 설정
Step 4: 임베딩 모델             Step 4: 스캔 + LLM 분류 (자동)
Step 5: 인덱싱                  Step 5: 분류 결과 확인/편집 + 인덱싱
```

**변경 이유:**
- Step 4에서 LLM을 호출해야 하므로 LLM 설정(Step 2)이 먼저 와야 함
- 스캔과 분류를 하나의 단계로 통합하여 UX 단순화
- Step 5에서 사용자가 분류 결과를 확인·수정한 후 인덱싱 시작

### 3.2 새로운 모듈: `src/categorizer.py`

xcath-rag의 `categorize_documents.py`, `filter_documents.py` 로직을 하나의 모듈로 통합.

```python
class DocumentCategorizer:
    """LLM 기반 문서 카테고리 분류기 (분류 전용 경량 LLM 사용)"""

    def __init__(self, classify_llm_base_url: str, classify_llm_model: str):
        self.llm_url = classify_llm_base_url
        self.llm_model = classify_llm_model

    def categorize_batch(self, files: list[dict], batch_size=30) -> Generator:
        """파일 목록을 배치로 나누어 LLM에 분류 요청.
        각 배치 완료 시 결과를 yield (SSE 스트리밍용)."""
        ...

    def filter_batch(self, files: list[dict], batch_size=30) -> Generator:
        """RAG 적합성 판단 (INCLUDE/EXCLUDE)."""
        ...

    def load_cache(self, path: Path) -> dict:
        """기존 분류 결과 로드 (재분류 방지)."""
        ...

    def save_results(self, results: list[dict], path: Path):
        """categorize_final.json 저장."""
        ...
```

### 3.3 LLM 프롬프트

#### 메인 카테고리 분류

```
아래 파일 목록의 각 파일에 대해 문서 카테고리를 한국어로 부여하세요.
파일명과 경로를 보고 문서의 성격을 판단하여 간결한 카테고리명(2~6자)을 작성하세요.

파일 목록 (번호 - 경로):
{batch_files}

각 파일의 번호(id)와 카테고리를 JSON 배열로만 응답하세요:
[{"id": 1, "category_label": "...", "reason": "..."}]
```

#### 문서 필터링 (RAG 적합성)

```
파일명과 경로를 보고 이 문서가 RAG 시스템에 적합한지 판단하세요.

적합(INCLUDE): 절차서, 매뉴얼, 보고서, 교육자료, 기술문서, 가이드 등
부적합(EXCLUDE): 도면, BOM, 빈 템플릿, 외부 규격 원문, 사진/이미지 모음, 단순 메모

파일 목록 (번호 - 경로):
{batch_files}

JSON 배열로만 응답하세요:
[{"id": 1, "decision": "INCLUDE", "reason": "..."}]
```

> 서브 카테고리는 도메인 특화 기능이므로 1차에서는 제외. 필요 시 설정에서 활성화 가능하도록 설계.

### 3.4 데이터 구조

#### `index/categorize_final.json`

```json
{
  "version": 1,
  "created_at": "2026-03-09T12:00:00",
  "files": {
    "Design/spec.pdf": {
      "category_label": "설계",
      "decision": "INCLUDE",
      "reason": "설계 사양 문서"
    },
    "Drawings/mech_01.pdf": {
      "category_label": "도면",
      "decision": "EXCLUDE",
      "reason": "기계 도면 파일"
    }
  }
}
```

### 3.5 서버 API 변경

#### 새 엔드포인트

| 메서드 | 경로 | 설명 |
|--------|------|------|
| POST | `/api/setup/categorize` | 스캔 + LLM 분류 시작 (백그라운드) |
| GET | `/api/setup/categorize/stream` | 분류 진행 SSE 스트림 |
| GET | `/api/setup/categorize/result` | 분류 결과 조회 |
| PUT | `/api/setup/categorize/result` | 사용자가 분류 결과 수정 |

#### `/api/setup/categorize` 요청

```json
{
  "path": "D:/Documents/source",
  "classify_llm_base_url": "http://localhost:3000",
  "classify_llm_model": "gpt-4o-mini"
}
```

#### SSE 이벤트

```
event: progress
data: {"phase": "scan", "message": "파일 스캔 중...", "percent": 10}

event: progress
data: {"phase": "categorize", "message": "분류 중... (30/150)", "percent": 45}

event: progress
data: {"phase": "filter", "message": "필터링 중... (100/120)", "percent": 80}

event: done
data: {"total": 150, "include": 120, "exclude": 30, "categories": 8}
```

### 3.6 위자드 UI (Step 4: 스캔 + 분류)

```
┌─────────────────────────────────────────────┐
│  스캔 & 분류                                 │
│                                              │
│  문서 경로: D:/Documents/source              │
│  LLM 서버: http://localhost:3000             │
│                                              │
│  [스캔 & 분류 시작]                           │
│                                              │
│  ┌──────────────────────────────────────┐    │
│  │ ████████████████░░░░░░  65%          │    │
│  └──────────────────────────────────────┘    │
│  분류 중... (98/150)                         │
│                                              │
│  ┌──────────────────────────────────────┐    │
│  │ > 파일 스캔 완료: 150개 파일          │    │
│  │ > 분류 배치 1/5 완료                  │    │
│  │ > 분류 배치 2/5 완료                  │    │
│  └──────────────────────────────────────┘    │
│                                              │
│  [이전]                          [다음]      │
└─────────────────────────────────────────────┘
```

### 3.7 위자드 UI (Step 5: 결과 확인 + 인덱싱)

```
┌─────────────────────────────────────────────┐
│  분류 결과 & 인덱싱                          │
│                                              │
│  총 150개 파일 → 포함 120개 / 제외 30개       │
│                                              │
│  카테고리별:                                  │
│  ┌──────────────────────────────────────┐    │
│  │ ☑ 설계 (32개)                        │    │
│  │ ☑ 시험 (28개)                        │    │
│  │ ☑ SOP (25개)                         │    │
│  │ ☑ 교육자료 (18개)                    │    │
│  │ ☑ 기타 (17개)                        │    │
│  │ ☐ 도면 (30개) — 제외됨               │    │
│  └──────────────────────────────────────┘    │
│                                              │
│  [인덱싱 시작]                               │
│                                              │
│  [이전]                                      │
└─────────────────────────────────────────────┘
```

---

## 4. 구현 범위

### Phase A: 기반 모듈 (백엔드)

| # | 작업 | 파일 | 설명 |
|---|------|------|------|
| A1 | `DocumentCategorizer` 클래스 | `src/categorizer.py` (신규) | LLM 배치 분류, 필터링, 캐싱 |
| A2 | config 변수 추가 | `src/config.py` | `CATEGORIZE_BATCH_SIZE`, `CATEGORIZE_PATH` (이미 존재 확인) |
| A3 | LLM 통신 유틸 | `src/llm_client.py` (신규) | OpenAI 호환 API 클라이언트 (세션 기반 또는 직접 호출) |

### Phase B: 인덱싱 통합

| # | 작업 | 파일 | 설명 |
|---|------|------|------|
| B1 | scanner.py 수정 | `src/scanner.py` | `_extract_category()` 제거, 카테고리 없이 파일 목록만 반환 |
| B2 | build_index.py 수정 | `scripts/build_index.py` | Phase 1 전에 분류 단계 추가, `categorize_final.json` 기반 카테고리 적용 |
| B3 | 필터링 통합 | `scripts/build_index.py` | `decision: EXCLUDE` 파일 자동 스킵 |

### Phase C: 서버 API + 위자드 UI

| # | 작업 | 파일 | 설명 |
|---|------|------|------|
| C1 | 분류 API 엔드포인트 | `web/server.py` | `/api/setup/categorize`, SSE 스트림, 결과 조회/수정 |
| C2 | 위자드 단계 재구성 | `web/static/setup.html` | 5단계 → 새 순서 반영 |
| C3 | 위자드 JS 리팩터 | `web/static/js/setup.js` | 분류 진행 UI, 결과 편집 UI |
| C4 | 위자드 CSS 추가 | `web/static/css/setup.css` | 분류 결과 테이블, 카테고리 뱃지 스타일 |

### Phase D: 폴백 & 안정성

| # | 작업 | 설명 |
|---|------|------|
| D1 | LLM 미연결 시 폴백 | LLM 서버 접속 불가 시 폴더명 기반 분류로 자동 전환 |
| D2 | JSON 파싱 에러 복구 | LLM 응답 파싱 실패 시 재시도 (3회) + "미분류" 폴백 |
| D3 | 증분 분류 | 이미 분류된 파일은 스킵, 신규/변경 파일만 LLM 호출 |
| D4 | 분류 결과 관리자 패널 | admin 패널에서 분류 결과 확인/재분류 기능 |

---

## 5. 위자드 단계별 상세

### Step 1: 문서 경로 선택
- 폴더 브라우저로 서버 측 디렉토리 탐색 (구현 완료)
- 경로 선택 시 → Step 2로 진행 가능

### Step 2: LLM 서버 설정
- **분류용 LLM** (카테고리 분류 / 필터링): URL + 모델명
  - 경량 모델 권장 (파일 경로만 보고 판단, 빠르고 저렴)
  - 예: `gpt-4o-mini`, `gpt-5.1-codex-mini` 등
- **질의용 LLM** (RAG 질의 응답): URL + 모델명
  - 고성능 모델 권장 (문맥 이해, 정확한 답변 생성)
  - 예: `gpt-5.2`, `claude-sonnet-4-20250514` 등
- 동일 서버/모델 사용도 가능 (URL·모델명 같게 입력)
- **연결 테스트 버튼** → `POST /api/setup/test-llm` 으로 간단한 프롬프트 전송하여 응답 확인
- 연결 성공 시 → Step 3 진행 가능

### Step 3: 임베딩 모델 설정
- 임베딩 모델, 리랭커 모델 입력
- (기존 Step 4와 동일)

### Step 4: 스캔 & 분류
- "스캔 & 분류 시작" 버튼 클릭
- SSE로 진행 상황 실시간 표시:
  1. 파일 스캔 (0~15%)
  2. LLM 카테고리 분류 (15~70%)
  3. LLM 필터링 (70~95%)
  4. 결과 저장 (95~100%)
- 완료 시 → Step 5 자동 진행 또는 "다음" 활성화

### Step 5: 결과 확인 & 인덱싱
- 분류 결과 요약 (카테고리별 파일 수, 포함/제외 비율)
- 카테고리 체크박스로 포함/제외 토글
- 개별 파일 분류 결과 편집 (선택적, 펼침 영역)
- 설정 요약 테이블 (경로, LLM, 임베딩 모델)
- "인덱싱 시작" → 기존 인덱싱 플로우 동일

---

## 6. LLM 통신 방식

xcath-rag은 OpenCode의 세션 기반 API를 사용하지만, rag-platform은 범용 플랫폼이므로
**OpenAI 호환 Chat Completion API**를 직접 호출한다.

```python
# src/llm_client.py
async def chat_completion(
    base_url: str,
    model: str,
    messages: list[dict],
    temperature: float = 0.1,
) -> str:
    """OpenAI 호환 /v1/chat/completions 호출"""
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            f"{base_url}/v1/chat/completions",
            json={
                "model": model,
                "messages": messages,
                "temperature": temperature,
            },
            timeout=60.0,
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"]
```

### 6.1 LLM 이중 설정

xcath-rag와 동일하게, **분류용**과 **질의용** LLM을 별도로 설정할 수 있도록 한다.

| 설정 | 환경변수 | 용도 | 기본값 |
|------|----------|------|--------|
| 분류 서버 URL | `CLASSIFY_LLM_BASE_URL` | 카테고리 분류, 필터링 | `LLM_BASE_URL` 값 사용 |
| 분류 모델 | `CLASSIFY_LLM_MODEL` | 카테고리 분류, 필터링 | `LLM_MODEL` 값 사용 |
| 질의 서버 URL | `LLM_BASE_URL` | RAG 질의 응답, 쿼리 분해 | `http://localhost:3000` |
| 질의 모델 | `LLM_MODEL` | RAG 질의 응답 | `gpt-5.2` |

- `CLASSIFY_LLM_*` 미설정 시 `LLM_*` 값을 그대로 사용 (동일 모델 운용 가능)
- 위자드 Step 2에서 두 LLM을 각각 입력 (또는 "동일 서버 사용" 체크박스)

```python
# src/config.py 추가
CLASSIFY_LLM_BASE_URL = os.environ.get("CLASSIFY_LLM_BASE_URL", LLM_BASE_URL)
CLASSIFY_LLM_MODEL = os.environ.get("CLASSIFY_LLM_MODEL", LLM_MODEL)
```

---

## 7. 의존성

| 패키지 | 용도 | 비고 |
|---------|------|------|
| `httpx` | 비동기 HTTP 클라이언트 (LLM API 호출) | requirements.txt에 추가 |

기존 의존성(`fastapi`, `sse-starlette` 등)은 변경 없음.

---

## 8. 구현 순서 (권장)

```
A1 → A3 → A2 → B1 → B2 → B3 → C1 → C2 → C3 → C4 → D1 → D2 → D3 → D4
 │         │                        │
 └─ 기반 ──┘    └─── 인덱싱 통합 ───┘    └──── UI ────┘   └─ 안정성 ─┘
```

Phase A+B 완료 후 CLI에서 `python scripts/build_index.py`로 분류+인덱싱 검증 가능.
Phase C에서 위자드 UI 연동.
Phase D는 실 사용 중 발견되는 엣지 케이스 대응.

---

## 9. 지원 확장자 & 텍스트 추출 통일

### 9.1 확장자 변경

| | 현재 | 변경 후 |
|---|------|---------|
| 지원 | `.pdf`, `.docx`, `.pptx`, `.xlsx`, `.md` | `.txt`, `.md`, `.doc`, `.docx`, `.xlsx`, `.pdf` |
| 추가 | — | `.txt`, `.doc` |
| 제거 | — | `.pptx` |

**제거 이유:** 프레젠테이션(`.pptx`)은 텍스트 문서 RAG의 주 대상이 아님.
**추가 이유:** `.txt`(플레인 텍스트), `.doc`(레거시 Word)는 텍스트 문서로서 기본 지원 필요.

### 9.2 텍스트 추출 파이프라인 통일

**모든 문서를 MarkItDown으로 Markdown 변환 후 청킹.**

```
[입력 파일]
    │
    ├─ .txt  →  그대로 읽기 (이미 텍스트)
    ├─ .md   →  그대로 읽기 (이미 Markdown)
    ├─ .doc  →  MarkItDown 변환 → Markdown
    ├─ .docx →  MarkItDown 변환 → Markdown
    ├─ .xlsx →  MarkItDown 변환 → Markdown
    └─ .pdf  →  MarkItDown 변환 → Markdown
                 (실패 시 PyPDF2 → Tesseract OCR 폴백)
    │
    ▼
[Markdown 텍스트] → 청킹 → 임베딩
```

### 9.3 `src/loader.py` 변경사항

```python
SUPPORTED_EXTENSIONS = {".txt", ".md", ".doc", ".docx", ".xlsx", ".pdf"}

def load_document(path: Path) -> dict:
    ext = path.suffix.lower()

    if ext == ".txt":
        text = path.read_text(encoding="utf-8", errors="replace")
    elif ext == ".md":
        text = path.read_text(encoding="utf-8", errors="replace")
    elif ext in (".doc", ".docx", ".xlsx"):
        result = _markitdown.convert(str(path))
        text = _clean_markitdown_output(result.text_content)
    elif ext == ".pdf":
        result = _markitdown.convert(str(path))
        text = _clean_markitdown_output(result.text_content)
        if len(text.strip()) < 50:
            # 스캔 PDF 폴백: PyPDF2 → Tesseract OCR
            text = _ocr_fallback(path)

    return {"text": text, "format": ext.lstrip(".")}
```

### 9.4 수정 대상 파일

| 파일 | 변경 내용 |
|------|-----------|
| `src/loader.py` | `SUPPORTED_EXTENSIONS` 변경, PDF도 MarkItDown 우선 사용, `.txt`/`.doc` 로더 추가 |
| `web/server.py` | `SUPPORTED_EXTENSIONS` 동기화 |
| `scripts/setup.py` | `SUPPORTED_EXTENSIONS` 동기화 |

> `SUPPORTED_EXTENSIONS`를 `src/loader.py`에서만 정의하고 나머지는 import하여 단일 소스로 관리.

---

## 10. 리스크 & 고려사항

| 리스크 | 대응 |
|--------|------|
| LLM 서버 미설치/미연결 | 폴더명 기반 폴백 모드 자동 전환 |
| LLM 응답 JSON 파싱 실패 | 정규식 추출 + 이스케이프 복구 + 3회 재시도 |
| 대량 파일 시 LLM 비용/시간 | 배치 처리 (30개/배치) + 캐싱으로 재분류 방지 |
| 분류 품질 편차 | 사용자 편집 UI 제공 + 재분류 기능 |
| 위자드 순서 변경에 따른 기존 로직 파괴 | 기존 설정 파일(.env) 호환 유지 |
| MarkItDown PDF 변환 품질 | MarkItDown 우선 → 텍스트 부족 시 PyPDF2+OCR 폴백 체인 |
| `.doc` (레거시 Word) 변환 | MarkItDown이 내부적으로 처리; 실패 시 빈 텍스트 + 로그 경고 |
