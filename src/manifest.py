"""매니페스트 관리 — 증분 인덱싱용 파일 해시/청크 ID 추적"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

MANIFEST_VERSION = 1


def compute_file_hash(path: Path, sample_size: int = 8192) -> str:
    """파일의 partial SHA256 해시 계산.

    first 8KB + middle 8KB + last 8KB + mtime → SHA256.
    """
    path = Path(path)
    file_size = path.stat().st_size
    mtime = str(path.stat().st_mtime)

    h = hashlib.sha256()

    with open(path, "rb") as f:
        # first
        h.update(f.read(sample_size))

        # middle
        if file_size > sample_size * 2:
            mid = file_size // 2 - sample_size // 2
            f.seek(mid)
            h.update(f.read(sample_size))

        # last
        if file_size > sample_size:
            f.seek(max(0, file_size - sample_size))
            h.update(f.read(sample_size))

    h.update(mtime.encode("utf-8"))
    return h.hexdigest()


class IndexManifest:
    """증분 인덱싱 매니페스트 (index/manifest.json)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._data: dict = {"version": MANIFEST_VERSION, "files": {}}

    def load(self) -> None:
        """매니페스트 파일 로드. 없으면 빈 상태 유지."""
        if not self.path.is_file():
            logger.info("매니페스트 없음, 새로 생성 예정: %s", self.path)
            return
        with open(self.path, encoding="utf-8") as f:
            self._data = json.load(f)
        logger.info("매니페스트 로드: %d 파일 (%s)", len(self._data.get("files", {})), self.path)

    def save(self) -> None:
        """매니페스트 파일 저장."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(self._data, f, ensure_ascii=False, indent=2)
        logger.info("매니페스트 저장: %d 파일 → %s", len(self._data["files"]), self.path)

    def get(self, rel_path: str) -> dict | None:
        """경로로 매니페스트 항목 조회."""
        return self._data["files"].get(rel_path)

    def set(self, rel_path: str, file_hash: str, doc_id: str, chunk_ids: list[str]) -> None:
        """매니페스트 항목 추가/갱신."""
        self._data["files"][rel_path] = {
            "hash": file_hash,
            "doc_id": doc_id,
            "chunk_ids": chunk_ids,
            "indexed_at": datetime.now(timezone.utc).isoformat(),
        }

    def remove(self, rel_path: str) -> dict | None:
        """매니페스트 항목 제거. 반환: 제거된 항목 또는 None."""
        return self._data["files"].pop(rel_path, None)

    def all_paths(self) -> set[str]:
        """매니페스트에 등록된 모든 파일 경로."""
        return set(self._data["files"].keys())
