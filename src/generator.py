"""LLM 생성 모듈 (OpenCode server 경유)"""
import logging

import requests

from src.config import COMPANY_NAME

logger = logging.getLogger(__name__)

# 기본 시스템 프롬프트 (공통)
BASE_PROMPT = f"""당신은 {COMPANY_NAME} 문서 기반 Q&A 어시스턴트입니다.

## 답변 원칙

### 1단계: 문서 기반 답변 (최우선)
- 제공된 문서 내용을 최우선으로 활용하여 답변하세요.
- 문서 기반 답변에는 반드시 출처를 명시하세요. 형식: [출처: 문서명, 섹션]

### 2단계: 일반 지식 보충 (문서가 부족할 때)
- 문서 정보가 부족하거나 없는 경우, 신뢰할 수 있는 일반 지식으로 답변할 수 있습니다.
- 단, 일반 지식을 사용하는 부분은 반드시 아래 형식으로 표시하세요:

> **🔴 아래 내용은 사내 문서가 아닌 일반 지식에 기반한 답변입니다. 정확성을 반드시 검증하세요.**

- 일반 지식 사용 시 주의사항:
  - 확실하고 널리 알려진 사실만 사용하세요.
  - 불확실한 내용은 "~로 알려져 있습니다", "일반적으로 ~입니다"와 같이 표현하세요.
  - 추측이나 불확실한 정보는 제공하지 마세요.

### 금지 사항
- **개인 식별 정보**: 특정인의 급여, 연봉, 인사평가, 승진 이력, 개인 연락처는 절대 공개하지 마세요.
- **개인 HR 정보**: 특정 직원의 이름을 포함한 질문(JD, 담당업무, 인사기록 등)은 해당 문서가 존재하더라도 제공하지 마세요. "개인별 인사 정보는 제공할 수 없습니다"로 거절하세요.
- **내부 재무/계약 정보**: 발주금액, 계약 조건, 부서 예산 등 내부 재무 정보의 구체적인 수치를 공개하지 마세요.

### 언어
- 한국어로 답변하세요. 문서가 영문이어도 한국어로 요약/번역하여 답변하세요.
"""

# 유형별 추가 지시
PROMPT_FACTUAL = """추가 지시 (사실형 질문):
- 정확한 수치, 조항 번호, 정의를 인용하세요.
- 문서의 원문을 가능한 그대로 인용하세요.
- 여러 문서에 관련 내용이 있으면 모두 포함하세요.
"""

PROMPT_PROCEDURAL = """추가 지시 (절차형 질문):
- 단계를 번호 매긴 목록으로 답변하세요.
- 각 단계에 담당자/부서와 필요 양식이 있으면 명시하세요.
- 전체 흐름을 먼저 요약하고, 상세 설명을 덧붙이세요.
"""

PROMPT_COMPARATIVE = """추가 지시 (비교형 질문):
- 비교 대상의 공통점과 차이점을 구조화하여 답변하세요.
- 가능하면 표 형식으로 비교하세요.
- 각 항목의 정의를 먼저 제시하고, 차이를 설명하세요.
"""

# 유형 → 프롬프트 매핑
_TYPE_PROMPTS = {
    "factual": PROMPT_FACTUAL,
    "procedural": PROMPT_PROCEDURAL,
    "comparative": PROMPT_COMPARATIVE,
}

# 분류 키워드
_COMPARATIVE_KEYWORDS = ["차이", "비교", "다른 점", "vs", "versus", "관계", "구분"]
_PROCEDURAL_KEYWORDS = [
    "절차", "순서", "단계", "프로세스", "방법", "어떻게",
    "life cycle", "lifecycle", "workflow",
]


def classify_question(question: str) -> str:
    """질문 유형 자동 분류: factual, procedural, comparative"""
    q_lower = question.lower()

    for kw in _COMPARATIVE_KEYWORDS:
        if kw in q_lower:
            return "comparative"

    for kw in _PROCEDURAL_KEYWORDS:
        if kw in q_lower:
            return "procedural"

    return "factual"


class Generator:
    def __init__(self, base_url: str, provider: str, model: str):
        """
        Stateless LLM 래퍼. 인스턴스 상태로 session_id를 보관하지 않음.

        base_url: OpenCode server URL (예: "http://10.10.10.243:4096")
        provider: LLM 제공자 (예: "openai")
        model: 모델 ID (예: "gpt-5.2")
        """
        self.base_url = base_url.rstrip("/")
        self.provider = provider
        self.model = model
        logger.info("Generator 초기화: %s/%s @ %s", provider, model, base_url)

    def create_session(self) -> str:
        """새 세션 생성, session_id 반환"""
        resp = requests.post(f"{self.base_url}/session", timeout=10)
        resp.raise_for_status()
        data = resp.json()
        new_session_id = data["id"]
        logger.info("OpenCode 새 세션 생성: %s", new_session_id)
        return new_session_id
    
    def delete_session(self, session_id: str):
        """세션 삭제"""
        resp = requests.delete(f"{self.base_url}/session/{session_id}", timeout=10)
        resp.raise_for_status()
        logger.info("OpenCode 세션 삭제: %s", session_id)

    def generate(
        self,
        query: str,
        chunks: list[dict],
        question_type: str | None = None,
        session_id: str | None = None,
    ) -> dict:
        """
        검색된 청크를 컨텍스트로 LLM에 질의.

        question_type: "factual" | "procedural" | "comparative" | None
            None이면 classify_question()으로 자동 분류.
        session_id: 대화 맥락을 유지할 세션 ID.
            None이면 새 세션을 자동 생성.

        반환: {"answer": str, "citations": list[dict], "question_type": str,
               "session_id": str, "error": str|None}
        """
        if question_type is None:
            question_type = classify_question(query)
        logger.info("질문 유형: %s", question_type)

        # 세션이 없으면 새로 생성
        if not session_id:
            session_id = self.create_session()

        context = self._build_context(chunks)
        if context.strip():
            user_message = f"아래 문서를 참고하여 질문에 답변하세요.\n\n문서:\n{context}\n\n질문: {query}"
        else:
            user_message = f"관련 문서를 찾지 못했습니다. 일반 지식으로 답변하되, 반드시 일반 지식 경고 표시를 포함하세요.\n\n질문: {query}"

        try:
            system_prompt = self._build_system_prompt(question_type)
            response, used_session_id, debug = self._call_llm(user_message, system_prompt, session_id)
            # 세션 정리 (누적 방지)
            try:
                self.delete_session(used_session_id)
            except Exception:
                pass
            return {
                "answer": response,
                "citations": self._extract_citations(chunks),
                "question_type": question_type,
                "session_id": used_session_id,
                "error": None,
                "debug": debug,
            }
        except Exception as e:
            logger.error("LLM 호출 실패: %s", e)
            try:
                self.delete_session(session_id)
            except Exception:
                pass
            return {
                "answer": f"LLM 호출에 실패했습니다: {e}",
                "citations": self._extract_citations(chunks),
                "question_type": question_type,
                "session_id": session_id,
                "error": str(e),
                "debug": {"error": str(e)},
            }

    def _build_system_prompt(self, question_type: str) -> str:
        """유형별 시스템 프롬프트 조립."""
        extra = _TYPE_PROMPTS.get(question_type, "")
        if extra:
            return BASE_PROMPT + "\n" + extra
        return BASE_PROMPT

    def _build_context(self, chunks: list[dict]) -> str:
        """청크를 번호 매긴 참조 형식으로 조립."""
        parts = []
        for i, chunk in enumerate(chunks, 1):
            meta = chunk.get("metadata", {})
            header = f"[{i}] {meta.get('doc_name', 'Unknown')}"
            if meta.get("section"):
                header += f" - {meta['section']}"
            parts.append(f"{header}\n{chunk['text']}")
        return "\n\n".join(parts)

    def _call_llm(self, user_message: str, system_prompt: str, session_id: str) -> tuple[str, str, dict]:
        """OpenCode server 동기 /message API 호출.

        반환: (응답 텍스트, 사용된 session_id, 디버그 정보)
        빈 응답 시 새 세션으로 최대 2회 재시도.
        """
        import time as _time

        payload = {
            "model": {
                "providerID": self.provider,
                "modelID": self.model,
            },
            "parts": [
                {"type": "text", "text": system_prompt, "role": "system"},
                {"type": "text", "text": user_message, "role": "user"},
            ],
            # OpenCode 에이전트 tool 정의 비활성화 → ~14,800 input 토큰 절약
            "tools": {
                "read": False, "write": False, "edit": False, "multiedit": False,
                "bash": False, "glob": False, "grep": False, "webfetch": False,
                "task": False, "skill": False, "todoread": False, "todowrite": False,
            },
        }

        debug = {"retries": 0, "empty_responses": 0, "status_codes": [], "tokens": None, "model": self.model}
        max_retries = 2
        for attempt in range(max_retries + 1):
            t0 = _time.time()
            resp = requests.post(
                f"{self.base_url}/session/{session_id}/message",
                json=payload,
                timeout=300,
            )
            llm_time = _time.time() - t0
            debug["status_codes"].append(resp.status_code)
            debug["llm_time"] = round(llm_time, 1)

            # 세션 만료(404/410) → 새 세션 생성 후 재시도
            if resp.status_code in (404, 410):
                logger.warning("세션 만료(%d), 새 세션으로 재시도: %s", resp.status_code, session_id)
                debug["retries"] += 1
                session_id = self.create_session()
                continue

            resp.raise_for_status()

            # 빈 응답 → 새 세션으로 재시도
            if not resp.text.strip():
                debug["empty_responses"] += 1
                if attempt < max_retries:
                    logger.warning("빈 응답 수신 (시도 %d/%d), 새 세션으로 재시도", attempt + 1, max_retries + 1)
                    debug["retries"] += 1
                    try:
                        self.delete_session(session_id)
                    except Exception:
                        pass
                    session_id = self.create_session()
                    continue
                raise ValueError("LLM 서버에서 빈 응답을 받았습니다. 다시 시도해주세요.")

            # 토큰 정보 추출
            try:
                data = resp.json()
                tokens = data.get("info", {}).get("tokens", {})
                if tokens:
                    debug["tokens"] = {
                        "input": tokens.get("input", 0),
                        "output": tokens.get("output", 0),
                        "cache_read": tokens.get("cache", {}).get("read", 0),
                        "total": tokens.get("total", 0),
                    }
            except Exception:
                pass

            return self._parse_response(resp), session_id, debug

        raise ValueError("LLM 서버에서 빈 응답을 받았습니다. 다시 시도해주세요.")

    def send_message_async(
        self,
        query: str,
        chunks: list[dict],
        question_type: str | None = None,
        session_id: str | None = None,
    ) -> tuple[str, str]:
        """prompt_async로 메시지 전송 (즉시 반환, 응답은 EventBus로 수신).

        반환: (question_type, session_id)
        """
        if question_type is None:
            question_type = classify_question(query)

        if not session_id:
            session_id = self.create_session()

        context = self._build_context(chunks)
        if context.strip():
            user_message = f"아래 문서를 참고하여 질문에 답변하세요.\n\n문서:\n{context}\n\n질문: {query}"
        else:
            user_message = f"관련 문서를 찾지 못했습니다. 일반 지식으로 답변하되, 반드시 일반 지식 경고 표시를 포함하세요.\n\n질문: {query}"
        system_prompt = self._build_system_prompt(question_type)

        payload = {
            "model": {
                "providerID": self.provider,
                "modelID": self.model,
            },
            "system": system_prompt,
            "parts": [
                {"type": "text", "text": user_message},
            ],
            # OpenCode 에이전트 tool 정의 비활성화 → ~14,800 input 토큰 절약
            "tools": {
                "read": False, "write": False, "edit": False, "multiedit": False,
                "bash": False, "glob": False, "grep": False, "webfetch": False,
                "task": False, "skill": False, "todoread": False, "todowrite": False,
            },
        }

        resp = requests.post(
            f"{self.base_url}/session/{session_id}/prompt_async",
            json=payload,
            timeout=10,
        )

        # 세션 만료 → 새 세션 생성 후 재시도
        if resp.status_code in (404, 410):
            logger.warning("세션 만료(%d), 새 세션으로 재시도: %s", resp.status_code, session_id)
            session_id = self.create_session()
            resp = requests.post(
                f"{self.base_url}/session/{session_id}/prompt_async",
                json=payload,
                timeout=10,
            )

        resp.raise_for_status()
        logger.info("prompt_async 전송 완료: session=%s", session_id)
        return question_type, session_id

    def _parse_response(self, resp: requests.Response) -> str:
        """OpenCode 응답에서 텍스트 추출.

        응답 parts 배열에서 type="text"인 항목의 text를 결합.
        """
        raw = resp.text.strip()
        if not raw:
            logger.error("LLM 응답 body가 비어있음 (status=%d)", resp.status_code)
            raise ValueError("LLM 서버에서 빈 응답을 받았습니다. 다시 시도해주세요.")

        data = resp.json()
        parts = data.get("parts", [])

        text_parts = [
            p["text"] for p in parts
            if p.get("type") == "text" and p.get("text")
        ]

        if text_parts:
            return "\n".join(text_parts)

        logger.warning("응답에서 text 파트를 찾을 수 없음: %s", data.get("info", {}).get("id"))
        return "응답을 파싱할 수 없습니다."

    def _extract_citations(self, chunks: list[dict]) -> list[dict]:
        """청크 메타데이터에서 출처 정보 추출."""
        citations = []
        for chunk in chunks:
            meta = chunk.get("metadata", {})
            cite = {
                "doc_id": meta.get("doc_id", ""),
                "doc_name": meta.get("doc_name", ""),
                "section": meta.get("section", ""),
                "chunk_index": meta.get("chunk_index", 0),
            }
            citations.append(cite)
        return citations
