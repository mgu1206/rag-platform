"""LLM 기반 쿼리 분해 모듈 — 사용자 질문을 다각적 서브쿼리로 분해"""
import json
import logging
import re

import requests

logger = logging.getLogger(__name__)


DECOMPOSE_PROMPT = """당신은 RAG 검색 최적화 전문가입니다.
사용자 질문을 분석하여 관련 문서를 최대한 넓게 검색하기 위한 서브쿼리를 생성하세요.

규칙:
1. 원본 질문을 첫 번째 서브쿼리로 포함
2. 각 서브쿼리는 다른 관점의 키워드를 포함 (동일 키워드 반복 금지)
3. 한국어 + 영어 기술 용어를 혼합하여 BM25와 벡터 검색 양쪽 커버리지 확보
4. 구체적인 컴포넌트명, 프로토콜명, 표준번호를 포함하면 검색 정확도 향상
5. 3~{max_queries}개 생성

JSON 배열로만 반환하세요: ["쿼리1", "쿼리2", ...]"""


class QueryDecomposer:
    def __init__(self, base_url: str, model: str, provider: str = "openai"):
        """
        base_url: OpenCode server URL
        model: LLM 모델 ID
        provider: LLM 제공자 (예: "openai")
        """
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.provider = provider
        self._session_id: str | None = None
        logger.info("QueryDecomposer 초기화: %s/%s @ %s", provider, model, base_url)

    def _create_session(self) -> str:
        """매 호출마다 새 세션 생성 (누적 방지)"""
        resp = requests.post(f"{self.base_url}/session", timeout=10)
        resp.raise_for_status()
        sid = resp.json()["id"]
        logger.info("QueryDecomposer 세션 생성: %s", sid)
        return sid

    def _delete_session(self, session_id: str):
        """세션 삭제"""
        try:
            requests.delete(f"{self.base_url}/session/{session_id}", timeout=5)
        except Exception:
            pass

    def decompose(self, question: str, max_queries: int = 5) -> list[str]:
        """사용자 질문을 3~max_queries개 서브쿼리로 분해.

        LLM 호출 실패 시 원본 질문만 반환 (graceful fallback).

        반환: 서브쿼리 리스트 (첫 번째는 항상 원본 질문)
        """
        try:
            session_id = self._create_session()
            system_prompt = DECOMPOSE_PROMPT.format(max_queries=max_queries)
            user_message = f"다음 질문을 서브쿼리로 분해하세요:\n\n{question}"

            payload = {
                "model": {
                    "providerID": self.provider,
                    "modelID": self.model,
                },
                "parts": [
                    {"type": "text", "text": system_prompt, "role": "system"},
                    {"type": "text", "text": user_message, "role": "user"},
                ],
                # OpenCode 에이전트 tool 정의 비활성화 → input 토큰 절약
                "tools": {
                    "read": False, "write": False, "edit": False, "multiedit": False,
                    "bash": False, "glob": False, "grep": False, "webfetch": False,
                    "task": False, "skill": False, "todoread": False, "todowrite": False,
                },
            }

            resp = requests.post(
                f"{self.base_url}/session/{session_id}/message",
                json=payload,
                timeout=60,
            )

            # 세션 만료 → 새 세션으로 재시도
            if resp.status_code in (404, 410):
                logger.warning("QueryDecomposer 세션 만료, 재생성")
                self._session_id = None
                session_id = self._create_session()
                resp = requests.post(
                    f"{self.base_url}/session/{session_id}/message",
                    json=payload,
                    timeout=60,
                )

            resp.raise_for_status()

            # 응답 파싱
            raw = resp.text.strip()
            if not raw:
                logger.warning("QueryDecomposer: 빈 응답")
                return [question]

            data = resp.json()
            parts = data.get("parts", [])
            text = ""
            for p in parts:
                if p.get("type") == "text" and p.get("text"):
                    text += p["text"]

            # 세션 정리
            self._delete_session(session_id)

            # JSON 배열 추출
            sub_queries = self._parse_queries(text, question)
            logger.info(
                "쿼리 분해 완료: '%s' → %d개 서브쿼리",
                question[:50],
                len(sub_queries),
            )
            return sub_queries

        except Exception as e:
            logger.warning("쿼리 분해 실패 (원본 사용): %s", e)
            return [question]

    def _parse_queries(self, text: str, original: str) -> list[str]:
        """LLM 응답에서 JSON 배열 추출."""
        cleaned = text.strip()
        if "```" in cleaned:
            match = re.search(r"```(?:json)?\s*\n?(.*?)\n?```", cleaned, re.DOTALL)
            if match:
                cleaned = match.group(1).strip()

        try:
            queries = json.loads(cleaned)
            if not isinstance(queries, list) or not queries:
                return [original]

            queries = [str(q) for q in queries if q]
            if queries[0] != original:
                queries.insert(0, original)

            return queries
        except (json.JSONDecodeError, ValueError):
            logger.warning("서브쿼리 JSON 파싱 실패: %s", text[:100])
            return [original]
