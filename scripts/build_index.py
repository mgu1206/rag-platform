"""2단계 인덱싱 실행 스크립트

Phase 1: 텍스트 추출 + 청킹 → chunks.jsonl (GPU 불필요, 대량 병렬)
Phase 2: 대량 배치 임베딩 + Chroma/BM25 저장 (GPU 사용)

증분 인덱싱 동작:
  --full 없이 실행하면 변경 파일만 처리 (Phase 1 + 2 모두 증분)
  Phase 1: 변경/추가 파일만 추출, delta 파일 저장
  Phase 2: delta 읽어 old chunks 삭제 + new chunks upsert, BM25 재빌드

사용법:
  python scripts/build_index.py             # 증분 (Phase 1 + 2)
  python scripts/build_index.py --full      # 전체 재빌드 (Phase 1 + 2)
  python scripts/build_index.py --phase 1   # Phase 1만 (증분)
  python scripts/build_index.py --phase 2   # Phase 2만 (증분, delta 기반)
  python scripts/build_index.py --full --phase 1  # Phase 1만 전체 재추출
  python scripts/build_index.py --full --phase 2  # Phase 2만 전체 재임베딩
  python scripts/build_index.py --workers 12      # 추출 병렬 워커 수 지정
"""
import argparse
import io
import json
import logging
import os
import sys

# Windows cp1252 터미널 인코딩 우회
if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

# 프로젝트 루트를 sys.path에 추가
sys.path.insert(0, str(Path(__file__).parent.parent))

from src.config import (
    SOURCE_ROOT,
    EMBEDDING_MODEL,
    CHROMA_DIR,
    BM25_PATH,
    CHUNK_SIZE,
    CHUNK_OVERLAP,
    INDEX_DIR,
    MANIFEST_PATH,
    RAGIGNORE_PATH,
    CATEGORIZE_PATH,
    INDEX_BUILD_DIR,
    INDEX_PENDING_DIR,
)
from src.scanner import scan_documents
from src.manifest import IndexManifest, compute_file_hash
from src.loader import load_document
from src.chunker import chunk_text
_LOG_FILE = INDEX_DIR / "build.log"
INDEX_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
    handlers=[
        logging.FileHandler(str(_LOG_FILE), encoding="utf-8", mode="w"),
    ],
)
logger = logging.getLogger(__name__)


def _emit(step: str, current: int, total: int, message: str = ""):
    """구조화된 진행 상태를 stdout으로 출력 (서버가 파싱)."""
    import json as _j
    payload = {"step": step, "current": current, "total": total, "message": message}
    print(f"##PROGRESS##{_j.dumps(payload, ensure_ascii=False)}", flush=True)

CHUNKS_JSONL = INDEX_DIR / "chunks.jsonl"
EXTRACT_PROGRESS = INDEX_DIR / "extract_progress.json"
DELTA_PATH = INDEX_DIR / "phase1_delta.json"  # 증분 Phase 2용 delta 파일


def _compute_hashes(scanned: list[dict], max_workers: int = 8) -> dict[str, str]:
    """스캔된 파일들의 해시를 병렬 계산."""
    def _hash_one(entry: dict) -> tuple[str, str]:
        return entry["rel_path"], compute_file_hash(entry["abs_path"])

    results: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for rel_path, file_hash in pool.map(_hash_one, scanned):
            results[rel_path] = file_hash
    return results


def _diff(
    scanned: list[dict],
    hashes: dict[str, str],
    manifest: IndexManifest,
) -> tuple[list[dict], list[dict], list[str]]:
    """스캔 결과와 매니페스트를 비교하여 added/changed/removed 분류."""
    manifest_paths = manifest.all_paths()
    scanned_paths = {e["rel_path"] for e in scanned}

    added: list[dict] = []
    changed: list[dict] = []
    removed: list[str] = sorted(manifest_paths - scanned_paths)

    for entry in scanned:
        rel = entry["rel_path"]
        existing = manifest.get(rel)
        if existing is None:
            added.append(entry)
        elif existing["hash"] != hashes[rel]:
            changed.append(entry)

    return added, changed, removed


def _save_delta(
    added: list[dict],
    changed: list[dict],
    removed: list[str],
    manifest: IndexManifest,
) -> None:
    """Phase 1 diff 결과를 delta 파일로 누적 저장 (증분 Phase 2용).

    여러 번 Phase 1이 실행되면 delta를 누적하여 Phase 2가 모든 변경을 처리.
    """
    # 기존 delta 로드 (누적)
    if DELTA_PATH.exists():
        with open(DELTA_PATH, "r", encoding="utf-8") as f:
            delta = json.load(f)
    else:
        delta = {"added": [], "changed": {}, "removed": {}}

    existing_added = set(delta["added"])

    # added 누적
    for e in added:
        rel = e["rel_path"]
        if rel not in existing_added and rel not in delta["changed"]:
            delta["added"].append(rel)

    # changed 누적 (이미 추적된 경우 old_chunk_ids 보존)
    for e in changed:
        rel = e["rel_path"]
        if rel in delta["added"]:
            pass  # 이미 added로 추적 중 (Chroma에 없으므로 삭제 불필요)
        elif rel not in delta["changed"]:
            entry = manifest.get(rel)
            delta["changed"][rel] = entry.get("chunk_ids", []) if entry else []

    # removed 누적
    for rel in removed:
        if rel in delta["added"]:
            delta["added"].remove(rel)  # added였으면 Chroma에 없음 → 그냥 제거
        elif rel in delta["changed"]:
            old_cids = delta["changed"].pop(rel)
            delta["removed"][rel] = old_cids  # changed였으면 old_chunk_ids 삭제 필요
        elif rel not in delta["removed"]:
            entry = manifest.get(rel)
            delta["removed"][rel] = entry.get("chunk_ids", []) if entry else []

    with open(DELTA_PATH, "w", encoding="utf-8") as f:
        json.dump(delta, f, ensure_ascii=False)

    logger.info(
        "Delta 저장(누적): added=%d, changed=%d, removed=%d → %s",
        len(delta["added"]), len(delta["changed"]), len(delta["removed"]), DELTA_PATH,
    )


MAX_EXTRACT_MB = 50  # 이 크기 초과 파일은 skip (대용량 이미지 PDF/카탈로그 방지)


def _extract_one(entry: dict) -> tuple[dict, list[dict] | None, str | None]:
    """단일 문서의 텍스트 추출 + 청킹 (스레드 워커용)."""
    abs_path = entry["abs_path"]
    doc_id = entry["doc_id"]
    rel_path = entry["rel_path"]
    category = entry.get("category", "General")

    # 대용량 파일 skip
    try:
        size_mb = abs_path.stat().st_size / (1024 * 1024)
        if size_mb > MAX_EXTRACT_MB:
            return entry, None, f"파일 크기 초과 ({size_mb:.1f}MB)"
    except Exception:
        pass

    try:
        result = load_document(abs_path)
    except Exception as e:
        return entry, None, f"로드 실패: {e}"

    if not result["text"].strip():
        return entry, None, "텍스트 없음"

    metadata = {
        "doc_id": doc_id,
        "doc_name": abs_path.name,
        "category": category,
        "source_path": rel_path,
    }

    try:
        chunks = chunk_text(
            result["text"],
            metadata=metadata,
            chunk_size=CHUNK_SIZE,
            chunk_overlap=CHUNK_OVERLAP,
        )
    except Exception as e:
        return entry, None, f"청킹 실패: {e}"

    return entry, chunks, None


# ─────────────────────────────────────────────────
#  Phase 1: 텍스트 추출 + 청킹 → chunks.jsonl
# ─────────────────────────────────────────────────

def _load_progress() -> set[str]:
    """이미 추출 완료된 rel_path 집합 로드."""
    if EXTRACT_PROGRESS.exists():
        with open(EXTRACT_PROGRESS, "r", encoding="utf-8") as f:
            return set(json.load(f))
    return set()


def _save_progress(done: set[str]):
    """추출 진행 상황 저장."""
    with open(EXTRACT_PROGRESS, "w", encoding="utf-8") as f:
        json.dump(sorted(done), f)


def phase1_extract(targets: list[dict], hashes: dict[str, str],
                   workers: int, full: bool) -> tuple[int, int]:
    """Phase 1: 텍스트 추출 + 청킹 → chunks.jsonl

    - 이미 추출된 파일은 건너뜀 (재시작 안전)
    - 50개마다 progress 체크포인트 저장

    반환: (success_count, fail_count)
    """
    # 재시작 시 이미 완료된 파일 건너뛰기
    if full:
        done_set: set[str] = set()
        # full이면 기존 chunks.jsonl 삭제
        if CHUNKS_JSONL.exists():
            CHUNKS_JSONL.unlink()
        if EXTRACT_PROGRESS.exists():
            EXTRACT_PROGRESS.unlink()
    else:
        done_set = _load_progress()

    remaining = [e for e in targets if e["rel_path"] not in done_set]

    if not remaining:
        logger.info("Phase 1: 모든 파일이 이미 추출됨. 건너뜀.")
        return 0, 0

    logger.info(
        "=== Phase 1 시작: %d/%d 파일 추출, %d 워커 ===",
        len(remaining), len(targets), workers,
    )
    _emit("텍스트 추출", 0, len(targets), f"텍스트 추출 시작 (총 {len(targets)}개 파일)")

    success_count = 0
    fail_count = 0
    done_count = len(done_set)
    total = len(targets)
    checkpoint_interval = 50

    # append 모드로 JSONL 기록
    with open(CHUNKS_JSONL, "a", encoding="utf-8") as jsonl_f:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            future_map = {
                pool.submit(_extract_one, entry): entry
                for entry in remaining
            }

            for future in as_completed(future_map):
                entry, chunks, error = future.result()
                done_count += 1
                rel_path = entry["rel_path"]

                if error:
                    logger.warning(
                        "[%d/%d] 실패 (%s): %s",
                        done_count, total, entry["abs_path"].name, error,
                    )
                    fail_count += 1
                    done_set.add(rel_path)
                    _emit("텍스트 추출", done_count, total)
                    continue

                # JSONL에 청크 기록
                for chunk in chunks:
                    # 유니코드 surrogate 문자 제거 (JSON 인코딩 에러 방지)
                    safe_text = chunk["text"].encode("utf-8", "ignore").decode("utf-8")
                    safe_meta = {
                        k: v.encode("utf-8", "ignore").decode("utf-8") if isinstance(v, str) else v
                        for k, v in chunk["metadata"].items()
                    }
                    record = {
                        "doc_id": entry["doc_id"],
                        "rel_path": rel_path,
                        "hash": hashes[rel_path],
                        "category": entry.get("category", "General"),
                        "text": safe_text,
                        "metadata": safe_meta,
                    }
                    jsonl_f.write(json.dumps(record, ensure_ascii=False) + "\n")

                success_count += 1
                done_set.add(rel_path)

                logger.info(
                    "[%d/%d] %s → %d 청크",
                    done_count, total, entry["abs_path"].name, len(chunks),
                )
                _emit("텍스트 추출", done_count, total)

                # 주기적 체크포인트
                if done_count % checkpoint_interval == 0:
                    jsonl_f.flush()
                    _save_progress(done_set)

    # 최종 progress 저장
    _save_progress(done_set)

    logger.info(
        "Phase 1 완료: 성공=%d, 실패=%d, 총 추출=%d",
        success_count, fail_count, done_count,
    )
    return success_count, fail_count


# ─────────────────────────────────────────────────
#  Phase 2: 전체 재빌드 (--full)
# ─────────────────────────────────────────────────

def phase2_index(embed_batch_size: int = 64) -> tuple[int, int]:
    """Phase 2 전체: chunks.jsonl → 임베딩 → Chroma(delete+recreate) + BM25

    반환: (total_chunks, total_docs)
    """
    if not CHUNKS_JSONL.exists():
        logger.error("chunks.jsonl이 없습니다. Phase 1을 먼저 실행하세요.")
        return 0, 0

    # ── chunks.jsonl 로드 ──
    logger.info("chunks.jsonl 로드 중...")
    all_chunks: list[dict] = []
    doc_ids: set[str] = set()
    with open(CHUNKS_JSONL, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            record = json.loads(line)
            all_chunks.append(record)
            doc_ids.add(record["doc_id"])

    total_chunks = len(all_chunks)
    total_docs = len(doc_ids)
    logger.info("로드 완료: %d 청크, %d 문서", total_chunks, total_docs)

    if total_chunks == 0:
        logger.warning("인덱싱할 청크가 없습니다.")
        return 0, 0

    # ── Indexer 초기화 (GPU 임베딩 모델 로드) ──
    from src.indexer import Indexer
    import chromadb

    _emit("임베딩 모델 로딩", 0, 1, "임베딩 모델을 로딩하고 있습니다...")
    logger.info("임베딩 모델 로딩...")
    indexer = Indexer(
        embedding_model=EMBEDDING_MODEL,
        chroma_dir=CHROMA_DIR,
        bm25_path=BM25_PATH,
    )

    # ── Chroma 초기화 ──
    CHROMA_DIR.mkdir(parents=True, exist_ok=True)
    client = chromadb.PersistentClient(path=str(CHROMA_DIR))
    try:
        client.delete_collection("documents")
        logger.info("기존 Chroma collection 삭제 완료")
    except Exception:
        pass
    collection = client.create_collection("documents")

    # ── 중복 ID 제거 (역방향 dedup: 최신 청크 우선) ──
    # Phase 1 증분 실행 시 변경 파일 청크가 뒤에 추가되므로 역방향 dedup 필요
    seen_ids: set[str] = set()
    deduped: list[dict] = []
    for c in reversed(all_chunks):
        cid = f"{c['doc_id']}_{c['metadata']['chunk_index']}"
        if cid not in seen_ids:
            seen_ids.add(cid)
            deduped.append(c)
    deduped.reverse()

    if len(deduped) < len(all_chunks):
        logger.info(
            "중복 청크 제거: %d → %d (%d 제거)",
            len(all_chunks), len(deduped), len(all_chunks) - len(deduped),
        )
        all_chunks = deduped
        total_chunks = len(all_chunks)

    # ── 대량 배치 임베딩 ──
    texts = [c["text"] for c in all_chunks]
    metadatas = [c["metadata"] for c in all_chunks]
    chunk_ids = [
        f"{c['doc_id']}_{c['metadata']['chunk_index']}"
        for c in all_chunks
    ]

    import torch

    logger.info("=== 스트리밍 임베딩+저장 시작: %d 청크, batch_size=%d ===", total_chunks, embed_batch_size)
    _emit("임베딩", 0, total_chunks, f"임베딩 시작 (총 {total_chunks}개 청크)")
    embed_start = time.time()

    # GPU 임베딩과 Chroma 저장을 파이프라인 병렬 처리
    from concurrent.futures import ThreadPoolExecutor as _TPE, Future

    chroma_buf_ids: list[str] = []
    chroma_buf_emb: list[list[float]] = []
    chroma_buf_docs: list[str] = []
    chroma_buf_meta: list[dict] = []
    chroma_flush = 5000
    _chroma_executor = _TPE(max_workers=1)
    _pending_flush: Future | None = None

    def _do_flush(ids, embs, docs, metas):
        collection.upsert(ids=ids, embeddings=embs, documents=docs, metadatas=metas)

    for start in range(0, total_chunks, embed_batch_size):
        end = min(start + embed_batch_size, total_chunks)
        batch_texts_trunc = [t[:1500] for t in texts[start:end]]
        torch.cuda.empty_cache()
        batch_emb = indexer.model.encode(
            batch_texts_trunc, batch_size=embed_batch_size, show_progress_bar=False
        ).tolist()

        chroma_buf_ids.extend(chunk_ids[start:end])
        chroma_buf_emb.extend(batch_emb)
        chroma_buf_docs.extend(texts[start:end])
        chroma_buf_meta.extend(metadatas[start:end])

        if len(chroma_buf_ids) >= chroma_flush:
            # 이전 flush 완료 대기 후 새 flush 비동기 실행
            if _pending_flush is not None:
                _pending_flush.result()
            _pending_flush = _chroma_executor.submit(
                _do_flush,
                list(chroma_buf_ids), list(chroma_buf_emb),
                list(chroma_buf_docs), list(chroma_buf_meta),
            )
            logger.info("Chroma flush (async): %d/%d (%.1f%%)", end, total_chunks, end / total_chunks * 100)
            chroma_buf_ids.clear()
            chroma_buf_emb.clear()
            chroma_buf_docs.clear()
            chroma_buf_meta.clear()

        if start % (embed_batch_size * 5) == 0:
            torch.cuda.empty_cache()

        logger.info("임베딩 진행: %d/%d (%.1f%%)", end, total_chunks, end / total_chunks * 100)
        _emit("임베딩", end, total_chunks)

    # 이전 flush 완료 대기
    if _pending_flush is not None:
        _pending_flush.result()

    # 남은 버퍼 flush
    if chroma_buf_ids:
        _do_flush(chroma_buf_ids, chroma_buf_emb, chroma_buf_docs, chroma_buf_meta)

    _chroma_executor.shutdown(wait=True)

    embed_elapsed = time.time() - embed_start
    logger.info(
        "임베딩+저장 완료: %d 청크, %.1fs (%.0f 청크/s)",
        total_chunks, embed_elapsed, total_chunks / embed_elapsed,
    )
    logger.info("Chroma 저장 완료: %d 청크", collection.count())

    # ── BM25 재빌드 ──
    _emit("BM25 인덱스 생성", 0, 1, "BM25 검색 인덱스를 생성하고 있습니다...")
    logger.info("BM25 재빌드...")
    indexer.rebuild_bm25()
    _emit("BM25 인덱스 생성", 1, 1)

    # ── 매니페스트 업데이트 ──
    _emit("매니페스트 저장", 0, 1, "인덱스 정보를 저장하고 있습니다...")
    logger.info("매니페스트 업데이트...")
    manifest = IndexManifest(MANIFEST_PATH)

    doc_chunk_map: dict[str, list[str]] = {}
    doc_info: dict[str, dict] = {}
    for c, cid in zip(all_chunks, chunk_ids):
        did = c["doc_id"]
        if did not in doc_chunk_map:
            doc_chunk_map[did] = []
            doc_info[did] = {"rel_path": c["rel_path"], "hash": c["hash"]}
        doc_chunk_map[did].append(cid)

    for did, cids in doc_chunk_map.items():
        info = doc_info[did]
        manifest.set(info["rel_path"], info["hash"], did, cids)

    manifest.save()
    _emit("매니페스트 저장", 1, 1)
    logger.info("매니페스트 저장 완료: %d 문서", len(doc_chunk_map))

    # ── chunks.jsonl 정리 (중복 제거된 최신 상태로 덮어쓰기) ──
    _compact_chunks_jsonl(all_chunks)

    return total_chunks, total_docs


# ─────────────────────────────────────────────────
#  Phase 2: 증분 (delta 기반)
# ─────────────────────────────────────────────────

def phase2_index_incremental(embed_batch_size: int = 64) -> tuple[int, int]:
    """Phase 2 증분: delta 파일 기반으로 변경된 문서만 재임베딩.

    - old chunks → Chroma에서 삭제
    - new chunks → 임베딩 + upsert
    - BM25 → Chroma 전체에서 재빌드
    - manifest 업데이트
    - delta 파일 정리

    반환: (total_chunks_in_chroma, processed_docs)
    """
    if not DELTA_PATH.exists():
        logger.warning("phase1_delta.json 없음. 전체 재빌드로 전환합니다.")
        return phase2_index(embed_batch_size)

    with open(DELTA_PATH, "r", encoding="utf-8") as f:
        delta = json.load(f)

    added_paths: set[str] = set(delta.get("added", []))
    changed_info: dict[str, list[str]] = delta.get("changed", {})  # rel_path → old_chunk_ids
    removed_info: dict[str, list[str]] = delta.get("removed", {})  # rel_path → old_chunk_ids
    target_paths: set[str] = added_paths | set(changed_info.keys())

    old_chunk_ids: list[str] = []
    for cids in changed_info.values():
        old_chunk_ids.extend(cids)
    for cids in removed_info.values():
        old_chunk_ids.extend(cids)

    logger.info(
        "=== 증분 Phase 2: added=%d, changed=%d, removed=%d, delete_chunks=%d ===",
        len(added_paths), len(changed_info), len(removed_info), len(old_chunk_ids),
    )

    # ── Indexer 초기화 ──
    from src.indexer import Indexer
    import chromadb

    _emit("임베딩 모델 로딩", 0, 1, "임베딩 모델을 로딩하고 있습니다...")
    logger.info("임베딩 모델 로딩...")
    indexer = Indexer(
        embedding_model=EMBEDDING_MODEL,
        chroma_dir=CHROMA_DIR,
        bm25_path=BM25_PATH,
    )
    _emit("임베딩 모델 로딩", 1, 1)

    CHROMA_DIR.mkdir(parents=True, exist_ok=True)
    client = chromadb.PersistentClient(path=str(CHROMA_DIR))
    collection = client.get_or_create_collection("documents")

    # ── Old chunks 삭제 (changed + removed) ──
    if old_chunk_ids:
        batch = 5000
        for i in range(0, len(old_chunk_ids), batch):
            collection.delete(ids=old_chunk_ids[i : i + batch])
        logger.info("Old 청크 삭제 완료: %d개", len(old_chunk_ids))

    doc_chunk_map: dict[str, list[str]] = {}
    doc_info_map: dict[str, dict] = {}
    upserted_count = 0

    # ── New chunks 임베딩 + upsert ──
    if target_paths and CHUNKS_JSONL.exists():
        # chunks.jsonl 역방향 dedup → target 경로의 최신 청크만 추출
        all_lines: list[str] = []
        with open(CHUNKS_JSONL, "r", encoding="utf-8") as f:
            all_lines = f.readlines()

        seen_cids: set[str] = set()
        target_chunks: list[dict] = []
        for line in reversed(all_lines):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record.get("rel_path") not in target_paths:
                continue
            cid = f"{record['doc_id']}_{record['metadata']['chunk_index']}"
            if cid in seen_cids:
                continue
            seen_cids.add(cid)
            target_chunks.append(record)
        target_chunks.reverse()

        logger.info("임베딩 대상 청크: %d개", len(target_chunks))

        if target_chunks:
            import torch
            from concurrent.futures import ThreadPoolExecutor as _TPE2, Future as _Future2

            tc_total = len(target_chunks)
            _emit("임베딩", 0, tc_total, f"임베딩 시작 (총 {tc_total}개 청크)")
            texts = [c["text"] for c in target_chunks]
            chunk_ids = [f"{c['doc_id']}_{c['metadata']['chunk_index']}" for c in target_chunks]
            metadatas = [c["metadata"] for c in target_chunks]

            chroma_buf_ids: list[str] = []
            chroma_buf_emb: list[list[float]] = []
            chroma_buf_docs: list[str] = []
            chroma_buf_meta: list[dict] = []
            chroma_flush = 5000
            _chroma_exec = _TPE2(max_workers=1)
            _pend_flush: _Future2 | None = None

            def _do_upsert(ids, embs, docs, metas):
                collection.upsert(ids=ids, embeddings=embs, documents=docs, metadatas=metas)

            for start in range(0, tc_total, embed_batch_size):
                end = min(start + embed_batch_size, tc_total)
                torch.cuda.empty_cache()
                batch_emb = indexer.model.encode(
                    [t[:1500] for t in texts[start:end]],
                    batch_size=embed_batch_size,
                    show_progress_bar=False,
                ).tolist()

                chroma_buf_ids.extend(chunk_ids[start:end])
                chroma_buf_emb.extend(batch_emb)
                chroma_buf_docs.extend(texts[start:end])
                chroma_buf_meta.extend(metadatas[start:end])

                if len(chroma_buf_ids) >= chroma_flush:
                    if _pend_flush is not None:
                        _pend_flush.result()
                    _pend_flush = _chroma_exec.submit(
                        _do_upsert,
                        list(chroma_buf_ids), list(chroma_buf_emb),
                        list(chroma_buf_docs), list(chroma_buf_meta),
                    )
                    logger.info("Chroma upsert flush (async): %d/%d", end, tc_total)
                    chroma_buf_ids.clear()
                    chroma_buf_emb.clear()
                    chroma_buf_docs.clear()
                    chroma_buf_meta.clear()

                _emit("임베딩", end, tc_total)

            if _pend_flush is not None:
                _pend_flush.result()
            if chroma_buf_ids:
                _do_upsert(chroma_buf_ids, chroma_buf_emb, chroma_buf_docs, chroma_buf_meta)
            _chroma_exec.shutdown(wait=True)

            upserted_count = len(target_chunks)
            logger.info("Chroma upsert 완료: %d 청크", upserted_count)

            # doc_chunk_map 구성 (manifest 업데이트용)
            for c, cid in zip(target_chunks, chunk_ids):
                did = c["doc_id"]
                if did not in doc_chunk_map:
                    doc_chunk_map[did] = []
                    doc_info_map[did] = {"rel_path": c["rel_path"], "hash": c["hash"]}
                doc_chunk_map[did].append(cid)

    # ── BM25 재빌드 (Chroma 전체에서 조회) ──
    _emit("BM25 인덱스 생성", 0, 1, "BM25 검색 인덱스를 생성하고 있습니다...")
    logger.info("BM25 재빌드 (Chroma 전체)...")
    indexer.rebuild_bm25()
    _emit("BM25 인덱스 생성", 1, 1)

    # ── 매니페스트 업데이트 ──
    _emit("매니페스트 저장", 0, 1, "인덱스 정보를 저장하고 있습니다...")
    logger.info("매니페스트 업데이트...")
    manifest = IndexManifest(MANIFEST_PATH)
    manifest.load()

    for rel_path in removed_info:
        manifest.remove(rel_path)

    for did, cids in doc_chunk_map.items():
        info = doc_info_map[did]
        manifest.set(info["rel_path"], info["hash"], did, cids)

    manifest.save()

    # ── Delta 파일 정리 ──
    DELTA_PATH.unlink()
    logger.info("Delta 파일 정리 완료")

    total_chunks = collection.count()
    processed_docs = len(doc_chunk_map) + len(removed_info)
    logger.info(
        "증분 Phase 2 완료: Chroma 총 %d 청크, 처리 문서=%d",
        total_chunks, processed_docs,
    )
    return total_chunks, processed_docs


# ─────────────────────────────────────────────────
#  chunks.jsonl 정리 (중복 제거된 최신 상태로 압축)
# ─────────────────────────────────────────────────

def _compact_chunks_jsonl(deduped_chunks: list[dict]) -> None:
    """chunks.jsonl을 중복 제거된 최신 청크 목록으로 덮어쓰기."""
    if not deduped_chunks:
        return
    try:
        with open(CHUNKS_JSONL, "w", encoding="utf-8") as f:
            for chunk in deduped_chunks:
                f.write(json.dumps(chunk, ensure_ascii=False) + "\n")
        logger.info("chunks.jsonl 압축 완료: %d 청크", len(deduped_chunks))
    except Exception as e:
        logger.warning("chunks.jsonl 압축 실패: %s", e)


# ─────────────────────────────────────────────────
#  Shadow 빌드: index/_build/ 에서 빌드 후 _pending/ 으로 승격
#  (AGENT.md 무중단 증분 인덱싱 설계)
# ─────────────────────────────────────────────────

def _shadow_phase2(args) -> bool:
    """Shadow mode Phase 2.

    흐름:
      1. _build/ 생성 후 라이브 인덱스 복사
      2. 환경변수 INDEX_DIR=_build/ 로 Phase 2 subprocess 실행
      3. 성공 → _build/ 를 _pending/ 으로 승격
      4. 실패 → _build/ 삭제 (라이브 인덱스 무영향)
      5. 라이브 delta 파일 삭제 (shadow에서 적용 완료)

    반환: 성공 여부
    """
    import shutil
    import subprocess

    build_dir   = INDEX_BUILD_DIR
    pending_dir = INDEX_PENDING_DIR

    # ── 이전 실패 빌드 잔여물 정리 ──
    if build_dir.exists():
        logger.info("이전 shadow 빌드 잔여물 정리: %s", build_dir)
        shutil.rmtree(build_dir)

    # ── 라이브 인덱스 복사 ──
    logger.info("Shadow 빌드 시작: %s → %s", INDEX_DIR, build_dir)
    build_dir.mkdir(parents=True, exist_ok=True)

    copy_items = [
        ("chroma",          "dir"),
        ("bm25.pkl",        "file"),
        ("manifest.json",   "file"),
        ("chunks.jsonl",    "file"),
        ("phase1_delta.json", "file"),  # 없으면 건너뜀
    ]
    for name, kind in copy_items:
        src = INDEX_DIR / name
        dst = build_dir / name
        if kind == "dir" and src.is_dir():
            shutil.copytree(src, dst)
            logger.info("  복사: %s/ → _build/", name)
        elif kind == "file" and src.is_file():
            shutil.copy2(src, dst)
            logger.info("  복사: %s → _build/", name)

    # ── Phase 2 subprocess 실행 ──
    env = os.environ.copy()
    env["INDEX_DIR"] = str(build_dir)

    cmd = [
        sys.executable, __file__,
        "--phase", "2",
        "--embed-batch", str(args.embed_batch),
    ]
    if args.full:
        cmd.append("--full")

    logger.info("Shadow Phase 2 subprocess 실행 (INDEX_DIR=%s)", build_dir)
    result = subprocess.run(cmd, env=env)

    if result.returncode != 0:
        logger.error("Shadow Phase 2 실패 (returncode=%d). _build/ 삭제.", result.returncode)
        shutil.rmtree(build_dir, ignore_errors=True)
        return False

    # ── 성공: _pending/ 으로 승격 ──
    if pending_dir.exists():
        logger.info("이전 _pending/ 삭제")
        shutil.rmtree(pending_dir)

    build_dir.rename(pending_dir)
    logger.info("Shadow 빌드 승격: _build/ → _pending/")

    # 라이브 delta 파일 삭제 (shadow에서 적용 완료)
    if DELTA_PATH.exists():
        DELTA_PATH.unlink()
        logger.info("라이브 delta 파일 삭제: %s", DELTA_PATH)

    logger.info(
        "Shadow 빌드 완료. 서버 재시작 시 _pending/ 이 자동 적용됩니다.\n"
        "  적용 경로: %s", pending_dir,
    )
    return True


# ─────────────────────────────────────────────────
# ─────────────────────────────────────────────────
#  GPU VRAM 기반 배치 크기 자동 결정
# ─────────────────────────────────────────────────

def _auto_batch_size() -> int:
    """GPU VRAM 크기에 따라 임베딩 배치 크기를 자동 결정.

    BGE-m3-ko 기준 대략적 VRAM 사용량:
      batch=32  → ~2GB,  batch=64  → ~3GB
      batch=128 → ~5GB,  batch=256 → ~9GB
    """
    try:
        import torch
        if torch.cuda.is_available():
            vram_gb = torch.cuda.get_device_properties(0).total_mem / (1024 ** 3)
            logger.info("GPU VRAM: %.1f GB", vram_gb)
            if vram_gb >= 16:
                batch = 256
            elif vram_gb >= 8:
                batch = 128
            elif vram_gb >= 6:
                batch = 64
            elif vram_gb >= 4:
                batch = 32
            else:
                batch = 16
            logger.info("자동 배치 크기: %d (VRAM %.1f GB 기준)", batch, vram_gb)
            return batch
    except Exception as e:
        logger.warning("GPU 감지 실패: %s", e)

    # CPU 또는 감지 실패 시
    logger.info("CPU 모드: 배치 크기 32")
    return 32


# ─────────────────────────────────────────────────
#  메인
# ─────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description="RAG 인덱스 빌드 (2단계, 증분 지원)")
    parser.add_argument("--full", action="store_true", help="전체 재빌드 (증분 무시)")
    parser.add_argument("--phase", type=int, choices=[1, 2], default=0,
                        help="실행할 단계 (0=둘 다, 1=추출만, 2=임베딩만)")
    parser.add_argument("--workers", type=int, default=0,
                        help="Phase 1 병렬 워커 수 (0=CPU 코어 수 자동)")
    parser.add_argument("--embed-batch", type=int, default=0,
                        help="Phase 2 임베딩 배치 크기 (0=GPU VRAM 기반 자동)")
    parser.add_argument("--shadow", action="store_true",
                        help="무중단 모드: Phase 2를 _build/에서 실행 후 _pending/으로 승격")
    parser.add_argument("--unsync", action="store_true", help="OneDrive 클라우드 전용 전환")
    args = parser.parse_args()

    # 워커 수 자동 결정 (CPU 코어 수)
    if args.workers <= 0:
        args.workers = os.cpu_count() or 8
        logger.info("자동 워커 수: %d (CPU 코어 수)", args.workers)

    # 배치 크기 자동 결정
    if args.embed_batch <= 0:
        args.embed_batch = _auto_batch_size()

    run_phase1 = args.phase in (0, 1)
    run_phase2 = args.phase in (0, 2)

    start_time = time.time()

    # --full 시 기존 delta 파일 정리
    if args.full and DELTA_PATH.exists():
        DELTA_PATH.unlink()
        logger.info("전체 재빌드: 기존 delta 파일 삭제")

    if run_phase1:
        # ── 1. 스캔 ──
        _emit("문서 스캔", 0, 1, "소스 디렉토리를 스캔하고 있습니다...")
        logger.info("소스 디렉토리 스캔: %s", SOURCE_ROOT)
        scanned = scan_documents(SOURCE_ROOT, RAGIGNORE_PATH)
        logger.info("스캔 결과: %d 파일", len(scanned))
        _emit("문서 스캔", 1, 1, f"스캔 완료: {len(scanned)}개 파일")

        # ── 1b. 카테고리 필터 (categorize_final.json) ──
        if CATEGORIZE_PATH.is_file():
            import json as _json
            with open(CATEGORIZE_PATH, "r", encoding="utf-8") as _f:
                _cat = _json.load(_f)
            _files = _cat.get("files", {})
            # Filter: only INCLUDE files, and apply category from categorization
            before = len(scanned)
            filtered = []
            for e in scanned:
                info = _files.get(e["rel_path"])
                if info is None:
                    # Not categorized yet — include with default category
                    filtered.append(e)
                elif info.get("decision") == "EXCLUDE":
                    continue  # Skip excluded files
                else:
                    e["category"] = info.get("category_label", "General")
                    filtered.append(e)
            scanned = filtered
            logger.info("카테고리 필터 적용: %d → %d 파일", before, len(scanned))

        # ── 2. 매니페스트 + diff ──
        manifest = IndexManifest(MANIFEST_PATH)
        if not args.full:
            manifest.load()

        _emit("파일 해시 계산", 0, len(scanned), f"파일 변경 감지 중 ({len(scanned)}개 파일)...")
        logger.info("파일 해시 계산 중 (%d 파일)...", len(scanned))
        hashes = _compute_hashes(scanned)
        _emit("파일 해시 계산", len(scanned), len(scanned))
        added, changed, removed = _diff(scanned, hashes, manifest)
        targets = changed + added

        logger.info(
            "diff 결과: added=%d, changed=%d, removed=%d, unchanged=%d",
            len(added), len(changed), len(removed),
            len(scanned) - len(added) - len(changed),
        )

        # ── 증분 delta 저장 (Phase 2 증분용, full 제외) ──
        if not args.full and (added or changed or removed):
            _save_delta(added, changed, removed, manifest)

        if not targets and not removed:
            logger.info("변경 사항 없음.")
            if not run_phase2:
                return

        # ── Phase 1 실행 ──
        success, fail = phase1_extract(targets, hashes, args.workers, args.full)

        phase1_elapsed = time.time() - start_time
        logger.info(
            "Phase 1 소요 시간: %.1fs (성공=%d, 실패=%d)",
            phase1_elapsed, success, fail,
        )

        if args.phase == 1:
            logger.info("Phase 1 완료: %s", CHUNKS_JSONL)
            if not args.full and DELTA_PATH.exists():
                logger.info("Phase 2 실행: python scripts/build_index.py --phase 2")
            else:
                logger.info("Phase 2 실행: python scripts/build_index.py --full --phase 2")
            return

    if run_phase2:
        phase2_start = time.time()

        if args.shadow:
            # ── Shadow 모드: 무중단 빌드 ──
            ok = _shadow_phase2(args)
            if not ok:
                sys.exit(1)
            elapsed = time.time() - start_time
            print(f"\n{'='*50}\n  Shadow 빌드 완료 ({elapsed:.1f}s)\n"
                  f"  서버 재시작 시 _pending/ 이 자동 적용됩니다.\n{'='*50}")
        else:
            # ── 일반 모드 (직접 인덱스 수정) ──
            if args.full:
                total_chunks, total_docs = phase2_index(args.embed_batch)
            else:
                total_chunks, total_docs = phase2_index_incremental(args.embed_batch)

            phase2_elapsed = time.time() - phase2_start
            elapsed = time.time() - start_time

            mode = "전체 재빌드" if args.full else "증분"
            summary = f"""
{'=' * 50}
  Index Build Summary ({mode})
{'=' * 50}
  {'Phase 2 chunks':<20} {total_chunks:>10}
  {'Phase 2 docs':<20} {total_docs:>10}
  {'Phase 2 time':<20} {phase2_elapsed:>8.1f}s
  {'Total time':<20} {elapsed:>8.1f}s
  {'-' * 30}
  {'Chroma path':<20} {str(CHROMA_DIR)}
  {'BM25 path':<20} {str(BM25_PATH)}
  {'Manifest path':<20} {str(MANIFEST_PATH)}
  {'Chunks JSONL':<20} {str(CHUNKS_JSONL)}
{'=' * 50}"""
            print(summary)

    # cleanup: extract_progress 삭제
    if EXTRACT_PROGRESS.exists():
        EXTRACT_PROGRESS.unlink()


if __name__ == "__main__":
    main()
