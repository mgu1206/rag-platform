"""OpenCode 세션 기반 LLM API 클라이언트"""
import json
import logging
import re
from typing import Any

import httpx

logger = logging.getLogger(__name__)


async def chat_completion(
    base_url: str,
    model: str,
    messages: list[dict[str, str]],
    temperature: float = 0.1,
    timeout: float = 120.0,
) -> str:
    """OpenCode 세션 API를 통한 LLM 호출.

    1. 세션 생성
    2. 메시지 전송 (system + user 파트)
    3. 응답 수신
    4. 세션 삭제

    반환: assistant 메시지 텍스트
    """
    base = base_url.rstrip("/")

    async with httpx.AsyncClient() as client:
        # 1. 세션 생성
        resp = await client.post(f"{base}/session", timeout=10.0)
        resp.raise_for_status()
        session_id = resp.json()["id"]

        try:
            # 2. 메시지 구성 (parts 형식)
            parts = []
            for msg in messages:
                role = msg.get("role", "user")
                text = msg.get("content", "")
                if role == "system":
                    parts.append({"type": "text", "text": text, "role": "system"})
                else:
                    parts.append({"type": "text", "text": text, "role": "user"})

            # model 형식: { providerID, modelID }
            # model 문자열에서 providerID 추출 시도 (형식: "provider/model" 또는 그냥 "model")
            provider_id = "openai"
            model_id = model
            if "/" in model:
                parts_split = model.split("/", 1)
                provider_id = parts_split[0]
                model_id = parts_split[1]

            payload = {
                "model": {
                    "providerID": provider_id,
                    "modelID": model_id,
                },
                "parts": parts,
            }

            # 3. 메시지 전송
            resp = await client.post(
                f"{base}/session/{session_id}/message",
                json=payload,
                timeout=timeout,
            )
            resp.raise_for_status()
            data = resp.json()

            # 응답에서 assistant 텍스트 추출
            return _extract_assistant_text(data)

        finally:
            # 4. 세션 삭제 (cleanup)
            try:
                await client.delete(f"{base}/session/{session_id}", timeout=5.0)
            except Exception:
                pass


def _extract_assistant_text(data: Any) -> str:
    """OpenCode 메시지 응답에서 assistant 텍스트 추출.

    응답 형식이 다양할 수 있으므로 여러 형태 처리.
    """
    # 직접 텍스트인 경우
    if isinstance(data, str):
        return data

    # { content: "..." } 형태
    if isinstance(data, dict):
        if "content" in data:
            return str(data["content"])

        # { parts: [{ type: "text", text: "..." }] } 형태
        parts = data.get("parts", [])
        if isinstance(parts, list):
            texts = []
            for part in parts:
                if isinstance(part, dict) and part.get("type") == "text":
                    texts.append(part.get("text", ""))
            if texts:
                return "\n".join(texts)

        # { message: { content: "..." } } 형태
        msg = data.get("message", {})
        if isinstance(msg, dict) and "content" in msg:
            return str(msg["content"])

    # 리스트인 경우 (메시지 목록) — 마지막 assistant 메시지 추출
    if isinstance(data, list):
        for item in reversed(data):
            if isinstance(item, dict):
                role = item.get("role", "")
                if role == "assistant":
                    return _extract_assistant_text(item)
                # parts 기반
                parts = item.get("parts", [])
                for part in (parts if isinstance(parts, list) else []):
                    if isinstance(part, dict) and part.get("type") == "text":
                        return part.get("text", "")

    return str(data)


async def test_connection(base_url: str, model: str) -> dict[str, Any]:
    """LLM 서버 연결 테스트.

    반환: {"success": bool, "message": str, "model": str}
    """
    base = base_url.rstrip("/")
    try:
        async with httpx.AsyncClient() as client:
            # OpenCode 헬스 체크
            resp = await client.get(f"{base}/global/health", timeout=5.0)
            if resp.status_code == 200:
                return {"success": True, "message": "서버 연결 성공", "model": model}

            # 폴백: provider 확인
            resp = await client.get(f"{base}/provider", timeout=5.0)
            if resp.status_code == 200:
                data = resp.json()
                connected = data.get("connected", [])
                if connected:
                    return {"success": True, "message": f"연결됨 ({', '.join(connected)})", "model": model}
                return {"success": False, "message": "인증된 provider가 없습니다.", "model": model}

            return {"success": False, "message": f"서버 응답 오류: {resp.status_code}", "model": model}

    except httpx.ConnectError:
        return {"success": False, "message": f"서버에 연결할 수 없습니다: {base_url}", "model": model}
    except Exception as e:
        return {"success": False, "message": f"연결 실패: {e}", "model": model}


def parse_json_response(text: str) -> list[dict]:
    """LLM 응답에서 JSON 배열 추출. 다단계 파싱 시도.

    1차: 직접 JSON 파싱
    2차: ```json 블록 추출
    3차: [ ... ] 패턴 정규식 추출
    4차: 이스케이프 시퀀스 복구 후 재시도
    """
    # 1차: 직접 파싱
    text = text.strip()
    try:
        result = json.loads(text)
        if isinstance(result, list):
            return result
    except json.JSONDecodeError:
        pass

    # 2차: ```json ... ``` 블록 추출
    m = re.search(r'```(?:json)?\s*(\[.*?\])\s*```', text, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            pass

    # 3차: [ ... ] 패턴 추출
    m = re.search(r'\[.*\]', text, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            # 4차: 이스케이프 시퀀스 복구
            fixed = re.sub(r'\\(?!["\\/bfnrtu])', r'\\\\', m.group(0))
            try:
                return json.loads(fixed)
            except json.JSONDecodeError:
                pass

    logger.warning("JSON 파싱 실패: %s", text[:200])
    return []
