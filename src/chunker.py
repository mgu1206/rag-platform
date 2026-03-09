"""텍스트 청크 분할 모듈"""
import logging
import re
import unicodedata

logger = logging.getLogger(__name__)

# 섹션 헤딩 패턴 (순서 중요: 구체적 패턴 우선)
_SECTION_PATTERNS = [
    r"^(?=Section\s+\d)",          # Section 1, Section 1.2
    r"^(?=Chapter\s+\d)",          # Chapter 1
    r"^(?=제\s*\d+\s*조)",         # 제1조, 제 1 조
    r"^(?=제\s*\d+\s*장)",         # 제1장
    r"^(?=\d+\.\d+\.\d+[\s.])",   # 5.1.1 (3단계 넘버링)
    r"^(?=\d+\.\d+[\s.])",        # 5.1 (2단계 넘버링)
]
_SECTION_RE = re.compile("|".join(_SECTION_PATTERNS), re.MULTILINE)

# 섹션 이름 추출용
_HEADING_RE = re.compile(
    r"^(Section\s+[\d.]+|Chapter\s+\d+|제\s*\d+\s*[조장]|[\d.]+)\s*(.*)"
)


def estimate_tokens(text: str) -> int:
    """텍스트의 대략적인 토큰 수 추정.

    영문: 단어 수 x 1.3
    한국어: 글자 수 / 1.5
    혼합: 영문 단어 + 한국어 글자 기반 추정
    """
    if not text:
        return 0

    ko_chars = 0
    en_words = []
    current_word: list[str] = []

    for ch in text:
        if unicodedata.category(ch).startswith("Lo"):
            # CJK/한글 문자
            ko_chars += 1
            if current_word:
                en_words.append("".join(current_word))
                current_word = []
        elif ch.isalnum():
            current_word.append(ch)
        else:
            if current_word:
                en_words.append("".join(current_word))
                current_word = []

    if current_word:
        en_words.append("".join(current_word))

    en_tokens = int(len(en_words) * 1.3)
    ko_tokens = int(ko_chars / 1.5)
    return en_tokens + ko_tokens


def _split_by_sections(text: str) -> list[dict]:
    """섹션 헤딩 기반으로 1차 분할.

    반환: [{"text": str, "section": str}, ...]
    """
    split_points = [m.start() for m in _SECTION_RE.finditer(text)]

    if not split_points:
        return [{"text": text, "section": ""}]

    sections: list[dict] = []

    # 첫 섹션 헤딩 이전 텍스트
    if split_points[0] > 0:
        preamble = text[: split_points[0]].strip()
        if preamble:
            sections.append({"text": preamble, "section": "preamble"})

    for i, start in enumerate(split_points):
        end = split_points[i + 1] if i + 1 < len(split_points) else len(text)
        chunk_text = text[start:end].strip()
        if not chunk_text:
            continue

        # 섹션 이름 추출
        first_line = chunk_text.split("\n", 1)[0]
        m = _HEADING_RE.match(first_line)
        section_name = m.group(1).strip() if m else first_line[:50]

        sections.append({"text": chunk_text, "section": section_name})

    return sections


def _split_by_tokens(
    text: str, chunk_size: int, chunk_overlap: int
) -> list[str]:
    """토큰 수 기반으로 2차 분할 (오버랩 적용).

    문장 경계를 존중하여 분할.
    """
    # 문장 단위로 분리 (마침표, 줄바꿈 기준)
    sentences = re.split(r"(?<=[.!?。\n])\s*", text)
    sentences = [s for s in sentences if s.strip()]

    if not sentences:
        return []

    chunks: list[str] = []
    current_sentences: list[str] = []
    current_tokens = 0

    for sentence in sentences:
        sent_tokens = estimate_tokens(sentence)

        if current_tokens + sent_tokens > chunk_size and current_sentences:
            chunks.append(" ".join(current_sentences))

            # 오버랩: 뒤에서부터 overlap 토큰만큼 유지
            overlap_sentences: list[str] = []
            overlap_tokens = 0
            for s in reversed(current_sentences):
                s_tokens = estimate_tokens(s)
                if overlap_tokens + s_tokens > chunk_overlap:
                    break
                overlap_sentences.insert(0, s)
                overlap_tokens += s_tokens

            current_sentences = overlap_sentences
            current_tokens = overlap_tokens

        current_sentences.append(sentence)
        current_tokens += sent_tokens

    if current_sentences:
        chunks.append(" ".join(current_sentences))

    return chunks


def chunk_text(
    text: str,
    metadata: dict,
    chunk_size: int = 800,
    chunk_overlap: int = 100,
) -> list[dict]:
    """텍스트를 청크로 분할.

    1차: 섹션/헤딩 기반 분할
    2차: chunk_size 초과 시 토큰 수 기반 분할 (오버랩 적용)
    작은 청크(100 토큰 미만)는 다음 청크와 병합.

    반환: [{"text": str, "metadata": {doc_id, section, chunk_index, ...}}, ...]
    """
    if not text or not text.strip():
        logger.warning("빈 텍스트 입력 (doc_id=%s)", metadata.get("doc_id", "?"))
        return []

    # 1차: 섹션 기반 분할
    sections = _split_by_sections(text)
    logger.info(
        "섹션 분할 완료: %d개 섹션 (doc_id=%s)",
        len(sections),
        metadata.get("doc_id", "?"),
    )

    # 2차: 큰 섹션을 토큰 기반으로 추가 분할
    # 문자 수 하드캡: estimate_tokens 부정확 시 안전장치 (한국어 ~1.5, 영문 ~4 chars/token)
    max_chars = chunk_size * 3  # 800 tok × 3 = 2400 chars
    raw_chunks: list[dict] = []
    for section in sections:
        token_count = estimate_tokens(section["text"])
        char_count = len(section["text"])
        if token_count <= chunk_size and char_count <= max_chars:
            raw_chunks.append(section)
        else:
            sub_texts = _split_by_tokens(
                section["text"], chunk_size, chunk_overlap
            )
            for sub in sub_texts:
                raw_chunks.append({
                    "text": sub,
                    "section": section["section"],
                })

    # 작은 청크 병합 (100 토큰 미만)
    min_tokens = 100
    merged: list[dict] = []
    for chunk in raw_chunks:
        if merged and estimate_tokens(merged[-1]["text"]) < min_tokens:
            merged[-1]["text"] += "\n" + chunk["text"]
            if chunk["section"] and not merged[-1]["section"]:
                merged[-1]["section"] = chunk["section"]
        else:
            merged.append(dict(chunk))

    # 마지막 청크도 확인
    if len(merged) > 1 and estimate_tokens(merged[-1]["text"]) < min_tokens:
        merged[-2]["text"] += "\n" + merged[-1]["text"]
        merged.pop()

    # 문자 수 하드캡: estimate_tokens 부정확 시 최종 안전장치
    final: list[dict] = []
    for chunk in merged:
        if len(chunk["text"]) > max_chars:
            # 문자 수 기준으로 강제 분할
            text = chunk["text"]
            while text:
                # 분할 지점: max_chars 이내에서 마지막 줄바꿈 또는 마침표
                if len(text) <= max_chars:
                    final.append({"text": text, "section": chunk["section"]})
                    break
                cut = text.rfind("\n", 0, max_chars)
                if cut < max_chars // 2:
                    cut = text.rfind(". ", 0, max_chars)
                if cut < max_chars // 2:
                    cut = max_chars
                final.append({"text": text[:cut].strip(), "section": chunk["section"]})
                text = text[cut:].strip()
        else:
            final.append(chunk)

    # 메타데이터 부여
    results: list[dict] = []
    for i, chunk in enumerate(final):
        chunk_meta = {
            **metadata,
            "section": chunk["section"],
            "chunk_index": i,
            "token_estimate": estimate_tokens(chunk["text"]),
        }
        results.append({"text": chunk["text"], "metadata": chunk_meta})

    logger.info(
        "청킹 완료: %d개 청크 생성 (doc_id=%s)",
        len(results),
        metadata.get("doc_id", "?"),
    )
    return results
