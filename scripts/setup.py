"""초기 설정 위자드 — 새 환경에서 RAG 시스템 구성

사용법:
  python scripts/setup.py
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

SUPPORTED_EXTENSIONS = {".pdf", ".docx", ".pptx", ".xlsx", ".md"}
PROJECT_ROOT = Path(__file__).resolve().parent.parent


# ── 유틸리티 ──────────────────────────────────────────


def format_size(size_bytes: int) -> str:
    """바이트를 읽기 좋은 형식으로 변환"""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 ** 2:
        return f"{size_bytes / 1024:.1f} KB"
    elif size_bytes < 1024 ** 3:
        return f"{size_bytes / 1024 ** 2:.1f} MB"
    else:
        return f"{size_bytes / 1024 ** 3:.1f} GB"


def scan_directory(root: Path) -> list[dict]:
    """1단계 깊이 폴더 스캔, 파일 수/용량 반환

    Returns:
        [{name, path, file_count, total_size}] — 이름순 정렬
    """
    folders: list[dict] = []
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
    except PermissionError:
        print(f"  [오류] 접근 권한이 없습니다: {root}")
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
            "path": str(root),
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
            "path": str(entry),
            "file_count": file_count,
            "total_size": total_size,
            "is_root": False,
        })

    return folders


# ── 프롬프트 함수들 ──────────────────────────────────


def prompt_source_root() -> Path:
    """소스 문서 경로 입력"""
    while True:
        raw = input("소스 문서 경로를 입력하세요: ").strip()
        if not raw:
            print("  경로를 입력해 주세요.\n")
            continue
        raw = raw.strip("\"'")
        p = Path(raw)
        if not p.exists():
            print(f"  [오류] 경로가 존재하지 않습니다: {p}\n")
            continue
        if not p.is_dir():
            print(f"  [오류] 디렉토리가 아닙니다: {p}\n")
            continue
        return p.resolve()


def prompt_categories(folders: list[dict]) -> tuple[list[dict], list[dict]]:
    """임베딩할 카테고리(폴더) 선택.

    Returns:
        (selected, excluded) — 선택된 폴더, 제외된 폴더
    """
    if not folders:
        print("  지원되는 문서 파일이 없습니다.\n")
        return [], []

    total_files = sum(f["file_count"] for f in folders)
    total_size = sum(f["total_size"] for f in folders)

    print(f"\n  총 {total_files}개 문서, {format_size(total_size)}")
    print()
    print(f"  {'번호':>4}  {'상태':>4}  {'카테고리':<40} {'문서 수':>8} {'용량':>10}")
    print("  " + "-" * 72)
    for i, f in enumerate(folders, 1):
        print(
            f"  {i:>4}  {'[v]':>4}  {f['name']:<40} "
            f"{f['file_count']:>8} {format_size(f['total_size']):>10}"
        )
    print()
    print("  기본적으로 모든 카테고리가 선택되어 있습니다.")
    print("  제외할 카테고리 번호를 입력하세요.")
    print()

    raw = input(
        "제외할 번호 (쉼표 구분, 전체 포함하려면 Enter): "
    ).strip()

    if not raw:
        print("\n  모든 카테고리를 포함합니다.")
        return folders, []

    exclude_indices: set[int] = set()
    for token in raw.split(","):
        token = token.strip()
        if not token:
            continue
        try:
            idx = int(token)
        except ValueError:
            print(f"  [경고] 숫자가 아닙니다: {token}")
            continue
        if idx < 1 or idx > len(folders):
            print(f"  [경고] 범위 밖 번호: {idx}")
            continue
        exclude_indices.add(idx)

    selected = []
    excluded = []
    for i, f in enumerate(folders, 1):
        if i in exclude_indices:
            excluded.append(f)
        else:
            selected.append(f)

    # 결과 표시
    print()
    sel_files = sum(f["file_count"] for f in selected)
    sel_size = sum(f["total_size"] for f in selected)
    print(f"  선택: {len(selected)}개 카테고리, {sel_files}개 문서, {format_size(sel_size)}")
    if excluded:
        exc_names = [f["name"] for f in excluded]
        print(f"  제외: {', '.join(exc_names)}")

    return selected, excluded


def prompt_company_name() -> str:
    """회사명 입력"""
    raw = input("\n회사명을 입력하세요 (기본값: 사내): ").strip()
    return raw if raw else "사내"


def prompt_llm_url() -> str:
    """LLM 서버 URL 입력"""
    default = "http://localhost:3000"
    raw = input(f"\nLLM 서버 URL을 입력하세요 (기본값: {default}): ").strip()
    return raw if raw else default


# ── 파일 생성 ────────────────────────────────────────


def write_env_file(config: dict) -> None:
    """프로젝트 루트에 .env 파일 생성"""
    env_path = PROJECT_ROOT / ".env"

    if env_path.exists():
        answer = input(
            f"\n.env 파일이 이미 존재합니다. 덮어쓸까요? (y/N): "
        ).strip().lower()
        if answer not in ("y", "yes"):
            print("  .env 파일 생성을 건너뜁니다.")
            return

    lines = [
        "# RAG 시스템 설정 (setup.py 자동 생성)",
        f"SOURCE_ROOT={config['SOURCE_ROOT']}",
        f"COMPANY_NAME={config['COMPANY_NAME']}",
        f"LLM_BASE_URL={config['LLM_BASE_URL']}",
        "",
    ]
    env_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n  .env 파일 생성 완료: {env_path}")


def update_ragignore(excluded_folders: list[dict]) -> None:
    """.ragignore에 제외 폴더 추가 (기존 내용 유지)"""
    ragignore_path = PROJECT_ROOT / ".ragignore"

    existing = ""
    if ragignore_path.exists():
        existing = ragignore_path.read_text(encoding="utf-8")

    new_entries: list[str] = []
    for folder in excluded_folders:
        if folder.get("is_root"):
            continue
        pattern = f"**/{folder['name']}/**"
        if pattern not in existing:
            new_entries.append(pattern)

    if not new_entries:
        return

    if existing and not existing.endswith("\n"):
        existing += "\n"

    block = "\n# setup.py 제외 카테고리\n"
    block += "\n".join(new_entries) + "\n"

    ragignore_path.write_text(existing + block, encoding="utf-8")
    print(f"  .ragignore 업데이트 완료: {len(new_entries)}개 카테고리 제외")


# ── 메인 ─────────────────────────────────────────────


def main() -> None:
    print("=" * 60)
    print("  RAG 시스템 초기 설정")
    print("=" * 60)
    print()

    # 1. 소스 경로
    source_root = prompt_source_root()

    # 2. 폴더 스캔 & 카테고리 선택
    print(f"\n폴더 스캔 중: {source_root}")
    folders = scan_directory(source_root)
    selected, excluded = prompt_categories(folders)

    if not selected:
        print("\n  [오류] 선택된 카테고리가 없습니다. 종료합니다.")
        sys.exit(1)

    # 3. 회사명
    company_name = prompt_company_name()

    # 4. LLM URL
    llm_url = prompt_llm_url()

    # 5. 설정 저장
    config = {
        "SOURCE_ROOT": str(source_root),
        "COMPANY_NAME": company_name,
        "LLM_BASE_URL": llm_url,
    }
    write_env_file(config)

    if excluded:
        update_ragignore(excluded)

    # 6. 다음 단계 안내
    print()
    print("=" * 60)
    print("  설정 완료!")
    print(f"  .env 파일: {PROJECT_ROOT / '.env'}")
    print()
    print("  다음 단계:")
    print("    1. python scripts/build_index.py    # 인덱싱 실행")
    print("    2. python run_web.py                # 웹 서버 시작")
    print("=" * 60)


if __name__ == "__main__":
    main()
