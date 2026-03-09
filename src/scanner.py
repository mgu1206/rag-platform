"""디렉토리 스캐너 — SOURCE_ROOT 재귀 스캔하여 지원 파일 목록 생성"""
import hashlib
import logging
from pathlib import Path

import pathspec

from src.loader import SUPPORTED_EXTENSIONS

logger = logging.getLogger(__name__)

# 기본 제외 패턴 (.ragignore 없어도 항상 적용)
_DEFAULT_EXCLUDES = ["desktop.ini", "Thumbs.db", "~$*"]


def _load_ragignore(ragignore_path: Path | None) -> pathspec.PathSpec | None:
    """`.ragignore` 파일을 로드하여 PathSpec 반환."""
    patterns = list(_DEFAULT_EXCLUDES)
    if ragignore_path and ragignore_path.is_file():
        text = ragignore_path.read_text(encoding="utf-8", errors="replace")
        patterns.extend(text.splitlines())
        logger.info(".ragignore 로드: %s (%d줄)", ragignore_path, len(text.splitlines()))
    return pathspec.PathSpec.from_lines("gitwildmatch", patterns)


def _make_doc_id(rel_path: str) -> str:
    """상대경로 → SHA256 앞 12자."""
    return hashlib.sha256(rel_path.encode("utf-8")).hexdigest()[:12]


def _extract_category(rel_path: str) -> str:
    """상대경로에서 카테고리 추출.

    일반 문서: 최상위 폴더명
      예: "0. Quality Documents/1. QM/XCT-QM-001.pdf" → "0. Quality Documents"
    Confluence 문서: "confluence/{space_key}"
      예: "confluence/ModelX/123_PageTitle.md" → "confluence/ModelX"
    루트 직하 파일 → "General"
    """
    parts = rel_path.replace("\\", "/").split("/")
    if len(parts) <= 1:
        return "General"
    if parts[0] == "confluence" and len(parts) >= 3:
        return f"confluence/{parts[1]}"
    return parts[0]


def scan_documents(
    source_root: Path,
    ragignore_path: Path | None = None,
) -> list[dict]:
    """SOURCE_ROOT를 재귀 스캔하여 지원 파일 목록 생성.

    반환: [{"rel_path": str, "abs_path": Path, "category": str, "doc_id": str}, ...]
    """
    source_root = Path(source_root)
    if not source_root.is_dir():
        raise FileNotFoundError(f"SOURCE_ROOT 없음: {source_root}")

    spec = _load_ragignore(ragignore_path)

    results: list[dict] = []
    skipped = 0

    for abs_path in source_root.rglob("*"):
        if not abs_path.is_file():
            continue

        # 확장자 필터
        if abs_path.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue

        rel_path = str(abs_path.relative_to(source_root))
        # Windows 경로를 POSIX로 정규화 (매니페스트 키 일관성)
        rel_posix = rel_path.replace("\\", "/")

        # .ragignore 매칭
        if spec and spec.match_file(rel_posix):
            skipped += 1
            continue

        results.append({
            "rel_path": rel_posix,
            "abs_path": abs_path,
            "category": _extract_category(rel_posix),
            "doc_id": _make_doc_id(rel_posix),
        })

    logger.info(
        "스캔 완료: %d 파일 발견, %d 제외 (source_root=%s)",
        len(results), skipped, source_root,
    )
    return results
