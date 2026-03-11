"""OpenCode SSE EventBus — /global/event 구독 + sessionID별 라우팅"""
import json
import logging
import threading
import time
from queue import Queue, Empty

import requests

logger = logging.getLogger(__name__)

# 관심 있는 이벤트 타입
_INTERESTING_TYPES = frozenset({
    "message.part.updated",
    "message.updated",
    "session.error",
    "session.status",
})


class EventBus:
    """Daemon 스레드에서 OpenCode /global/event SSE를 구독하고,
    sessionID별 Queue로 이벤트를 라우팅한다."""

    def __init__(self, base_url: str):
        self._base_url = base_url.rstrip("/")
        self._queues: dict[str, Queue] = {}
        self._lock = threading.Lock()
        self._running = False
        self._thread: threading.Thread | None = None

    # ── Public API ──────────────────────────────────

    def start(self):
        """SSE 리스너 daemon 스레드 시작."""
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._listen_loop, daemon=True)
        self._thread.start()
        logger.info("EventBus 시작: %s/global/event", self._base_url)

    def stop(self):
        """리스너 중지."""
        self._running = False
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None
        logger.info("EventBus 중지")

    def subscribe(self, session_id: str) -> Queue:
        """세션별 이벤트 큐 등록. 이미 있으면 기존 큐 반환."""
        with self._lock:
            if session_id not in self._queues:
                self._queues[session_id] = Queue()
                logger.debug("EventBus 구독: %s", session_id)
            return self._queues[session_id]

    def unsubscribe(self, session_id: str):
        """세션 큐 제거."""
        with self._lock:
            q = self._queues.pop(session_id, None)
            if q:
                logger.debug("EventBus 구독 해제: %s", session_id)

    # ── SSE Listener ────────────────────────────────

    def _listen_loop(self):
        """자동 재연결 SSE 리스너."""
        while self._running:
            try:
                self._listen()
            except Exception as e:
                if self._running:
                    logger.warning("EventBus SSE 연결 끊김: %s, 3초 후 재연결", e)
                    time.sleep(3)

    def _listen(self):
        """단일 SSE 연결 세션."""
        url = f"{self._base_url}/global/event"
        with requests.get(url, stream=True, timeout=(10, None)) as resp:
            resp.raise_for_status()
            resp.encoding = "utf-8"
            logger.info("EventBus SSE 연결됨")

            event_type = ""
            data_buf = []

            for raw_line in resp.iter_lines(decode_unicode=True):
                if not self._running:
                    break

                if raw_line is None:
                    continue

                line = raw_line

                if line.startswith("event:"):
                    event_type = line[6:].strip()
                elif line.startswith("data:"):
                    data_buf.append(line[5:].strip())
                elif line == "":
                    # 빈 줄 = 이벤트 경계
                    if data_buf:
                        self._dispatch(event_type, "\n".join(data_buf))
                    event_type = ""
                    data_buf = []

    def _dispatch(self, event_type: str, raw_data: str):
        """이벤트를 파싱하고 해당 세션 큐에 전달.

        실제 SSE 데이터 구조:
          {"directory": "...", "payload": {"type": "message.part.updated",
           "properties": {"part": {...}, "delta": "텍스트"}}}
        """
        try:
            envelope = json.loads(raw_data)
        except json.JSONDecodeError:
            return

        # GlobalEvent 구조: {"directory": "...", "payload": {...}}
        payload = envelope.get("payload", envelope)
        evt_type = payload.get("type", event_type)

        if evt_type not in _INTERESTING_TYPES:
            return

        # properties 안에 실제 데이터가 들어있음
        props = payload.get("properties", {})

        # sessionID 추출
        session_id = None
        if evt_type == "message.part.updated":
            part = props.get("part", {})
            session_id = part.get("sessionID")
        elif evt_type == "message.updated":
            info = props.get("info", {})
            session_id = info.get("sessionID")
        elif evt_type in ("session.error", "session.status"):
            session_id = props.get("sessionID")

        if not session_id:
            return

        with self._lock:
            q = self._queues.get(session_id)

        if q:
            q.put({"type": evt_type, "properties": props})
