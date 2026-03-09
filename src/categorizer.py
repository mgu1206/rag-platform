"""LLM 기반 문서 카테고리 분류기"""
import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncGenerator, Any

from src.llm_client import chat_completion, parse_json_response

logger = logging.getLogger(__name__)

# ── Prompts ──────────────────────────────────────

CATEGORIZE_PROMPT = """아래 파일 목록의 각 파일에 대해 문서 카테고리를 한국어로 부여하세요.
파일명과 경로를 보고 문서의 성격을 판단하여 간결한 카테고리명(2~6자)을 작성하세요.

파일 목록 (번호 - 경로):
{batch_files}

각 파일의 번호(id)와 카테고리를 JSON 배열로만 응답하세요 (다른 텍스트 없이):
[{{"id": 1, "category_label": "...", "reason": "..."}}]"""

FILTER_PROMPT = """파일명과 경로를 보고 이 문서가 RAG 시스템에 적합한지 판단하세요.

적합(INCLUDE): 절차서, 매뉴얼, 보고서, 교육자료, 기술문서, 가이드 등
부적합(EXCLUDE): 도면, BOM, 빈 템플릿, 외부 규격 원문, 사진/이미지 모음, 단순 메모

파일 목록 (번호 - 경로):
{batch_files}

JSON 배열로만 응답하세요 (다른 텍스트 없이):
[{{"id": 1, "decision": "INCLUDE", "reason": "..."}}]"""

MAX_RETRIES = 3


class DocumentCategorizer:
    """LLM 기반 문서 카테고리 분류기 (분류 전용 경량 LLM 사용)"""

    def __init__(self, llm_base_url: str, llm_model: str, batch_size: int = 30):
        self.llm_url = llm_base_url
        self.llm_model = llm_model
        self.batch_size = batch_size

    async def categorize_and_filter(
        self,
        files: list[dict],
        cache: dict[str, dict] | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """파일 목록을 분류 + 필터링. 진행 이벤트를 yield.

        files: [{"rel_path": str, ...}, ...]
        cache: 기존 categorize_final.json의 "files" 딕셔너리 (캐시)

        Yields events:
            {"type": "progress", "phase": "categorize"|"filter", "current": N, "total": M, "message": str}
            {"type": "batch_result", "phase": str, "results": [...]}
            {"type": "done", "results": dict}  # final categorize_final.json data
            {"type": "error", "message": str}
        """
        if cache is None:
            cache = {}

        # Separate cached vs uncached
        uncached = []
        results: dict[str, dict] = {}

        for f in files:
            rp = f["rel_path"]
            if rp in cache:
                results[rp] = cache[rp]
            else:
                uncached.append(f)

        if not uncached:
            yield {"type": "progress", "phase": "categorize", "current": len(files), "total": len(files), "message": "모든 파일이 캐시됨"}
            yield {"type": "done", "results": self._build_output(results)}
            return

        cached_count = len(files) - len(uncached)
        if cached_count > 0:
            yield {"type": "progress", "phase": "categorize", "current": 0, "total": len(uncached), "message": f"{cached_count}개 파일 캐시 사용, {len(uncached)}개 분류 필요"}

        # ── Phase 1: Categorize ──
        cat_results: dict[str, str] = {}  # rel_path -> category_label
        cat_reasons: dict[str, str] = {}  # rel_path -> reason
        batches = [uncached[i:i+self.batch_size] for i in range(0, len(uncached), self.batch_size)]

        for batch_idx, batch in enumerate(batches):
            batch_files_str = "\n".join(
                f"{i+1} - {f['rel_path']}" for i, f in enumerate(batch)
            )
            prompt = CATEGORIZE_PROMPT.format(batch_files=batch_files_str)

            parsed = await self._call_llm_with_retry(prompt)

            for item in parsed:
                idx = item.get("id", 0) - 1
                if 0 <= idx < len(batch):
                    rp = batch[idx]["rel_path"]
                    cat_results[rp] = item.get("category_label", "미분류")
                    cat_reasons[rp] = item.get("reason", "")

            # Fill missing
            for f in batch:
                rp = f["rel_path"]
                if rp not in cat_results:
                    cat_results[rp] = self._fallback_category(rp)
                    cat_reasons[rp] = "폴백: 폴더명 기반"

            done = min((batch_idx + 1) * self.batch_size, len(uncached))
            yield {
                "type": "progress",
                "phase": "categorize",
                "current": done,
                "total": len(uncached),
                "message": f"분류 중... ({done}/{len(uncached)})",
            }

        # ── Phase 2: Filter ──
        filter_results: dict[str, str] = {}  # rel_path -> INCLUDE/EXCLUDE
        filter_reasons: dict[str, str] = {}

        for batch_idx, batch in enumerate(batches):
            batch_files_str = "\n".join(
                f"{i+1} - {f['rel_path']}" for i, f in enumerate(batch)
            )
            prompt = FILTER_PROMPT.format(batch_files=batch_files_str)

            parsed = await self._call_llm_with_retry(prompt)

            for item in parsed:
                idx = item.get("id", 0) - 1
                if 0 <= idx < len(batch):
                    rp = batch[idx]["rel_path"]
                    decision = item.get("decision", "INCLUDE").upper()
                    filter_results[rp] = decision if decision in ("INCLUDE", "EXCLUDE") else "INCLUDE"
                    filter_reasons[rp] = item.get("reason", "")

            # Fill missing — default to INCLUDE (conservative)
            for f in batch:
                rp = f["rel_path"]
                if rp not in filter_results:
                    filter_results[rp] = "INCLUDE"
                    filter_reasons[rp] = "기본값"

            done = min((batch_idx + 1) * self.batch_size, len(uncached))
            yield {
                "type": "progress",
                "phase": "filter",
                "current": done,
                "total": len(uncached),
                "message": f"필터링 중... ({done}/{len(uncached)})",
            }

        # ── Merge results ──
        for f in uncached:
            rp = f["rel_path"]
            results[rp] = {
                "category_label": cat_results.get(rp, "미분류"),
                "decision": filter_results.get(rp, "INCLUDE"),
                "reason": cat_reasons.get(rp, "") or filter_reasons.get(rp, ""),
            }

        output = self._build_output(results)
        yield {"type": "done", "results": output}

    async def _call_llm_with_retry(self, prompt: str) -> list[dict]:
        """LLM 호출 + JSON 파싱, 최대 MAX_RETRIES 재시도."""
        messages = [
            {"role": "system", "content": "You are a document classifier. Respond only with valid JSON."},
            {"role": "user", "content": prompt},
        ]
        for attempt in range(MAX_RETRIES):
            try:
                raw = await chat_completion(
                    base_url=self.llm_url,
                    model=self.llm_model,
                    messages=messages,
                    temperature=0.1,
                )
                parsed = parse_json_response(raw)
                if parsed:
                    return parsed
                logger.warning("LLM 응답 파싱 실패 (시도 %d/%d)", attempt + 1, MAX_RETRIES)
            except Exception as e:
                logger.warning("LLM 호출 실패 (시도 %d/%d): %s", attempt + 1, MAX_RETRIES, e)
                if attempt < MAX_RETRIES - 1:
                    await asyncio.sleep(2)
        return []

    @staticmethod
    def _fallback_category(rel_path: str) -> str:
        """폴더명 기반 폴백 카테고리."""
        parts = rel_path.replace("\\", "/").split("/")
        if len(parts) <= 1:
            return "General"
        return parts[0]

    @staticmethod
    def _build_output(results: dict[str, dict]) -> dict:
        """categorize_final.json 형식으로 결과 구성."""
        include_count = sum(1 for v in results.values() if v.get("decision") != "EXCLUDE")
        exclude_count = sum(1 for v in results.values() if v.get("decision") == "EXCLUDE")
        categories = {}
        for v in results.values():
            label = v.get("category_label", "미분류")
            categories[label] = categories.get(label, 0) + 1

        return {
            "version": 1,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "stats": {
                "total": len(results),
                "include": include_count,
                "exclude": exclude_count,
                "categories": len(categories),
                "category_distribution": categories,
            },
            "files": results,
        }

    @staticmethod
    def load_cache(path: Path) -> dict[str, dict]:
        """기존 categorize_final.json에서 files 딕셔너리 로드."""
        if not path.is_file():
            return {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data.get("files", {})
        except Exception as e:
            logger.warning("캐시 로드 실패 (%s): %s", path, e)
            return {}

    @staticmethod
    def save_results(results: dict, path: Path) -> None:
        """categorize_final.json 저장."""
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=2)
        logger.info("분류 결과 저장: %s (%d 파일)", path, len(results.get("files", {})))
