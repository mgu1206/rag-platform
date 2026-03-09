"""문서 텍스트 추출 모듈

PDF: PyPDF2 → Tesseract OCR 병렬 (2단계 fallback)
DOCX/PPTX/XLSX: MarkItDown (구조 보존 Markdown 변환)

스캔 PDF 중 Tesseract OCR로도 텍스트 추출이 불가능한 경우,
해당 파일은 빈 텍스트로 반환됩니다.
이 경우 AI agent가 직접 Vision 모델을 사용하여 해당 PDF의
텍스트를 추출하고 인덱싱해야 합니다.
(build_index.py 실행 후 로그에서 "텍스트 없음" 파일 목록 확인)
"""
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from markitdown import MarkItDown

logger = logging.getLogger(__name__)

SUPPORTED_EXTENSIONS = {".pdf", ".docx", ".pptx", ".xlsx", ".md"}

# MarkItDown 인스턴스 (DOCX/PPTX/XLSX용, 싱글톤)
_markitdown = MarkItDown()


def load_pdf(path: Path) -> dict:
    """PDF에서 텍스트 추출.

    1단계: PyPDF2 텍스트 추출
    2단계 (텍스트 < 50자): Tesseract OCR fallback

    반환: {"text": str, "pages": [str, ...], "page_count": int, "ocr_used": bool}
    """
    import PyPDF2

    pages: list[str] = []
    try:
        with open(path, "rb") as f:
            reader = PyPDF2.PdfReader(f)
            for page in reader.pages:
                page_text = page.extract_text() or ""
                pages.append(page_text)
    except Exception as e:
        logger.warning("PDF 텍스트 추출 실패 (%s): %s", path.name, e)
        return {"text": "", "pages": [], "page_count": 0, "ocr_used": False}

    text = "\n".join(pages)

    # 텍스트가 거의 없으면 Tesseract OCR → Gemini CLI fallback 순서로 시도
    if len(text.strip()) < 50:
        ocr_text, ocr_pages = _ocr_pdf(path)
        if ocr_text:
            logger.info("Tesseract OCR fallback 사용: %s (%d chars)", path.name, len(ocr_text))
            return {"text": ocr_text, "pages": ocr_pages, "page_count": len(ocr_pages), "ocr_used": True}
        
        # 3단계: Gemini CLI fallback (Tesseract 실패 시)
        gemini_text = _gemini_ocr_pdf(path)
        if gemini_text:
            logger.info("Gemini CLI OCR fallback 사용: %s (%d chars)", path.name, len(gemini_text))
            # 페이지 구분은 어려우므로 전체를 한 페이지로 취급
            return {"text": gemini_text, "pages": [gemini_text], "page_count": 1, "ocr_used": True}

    return {"text": text, "pages": pages, "page_count": len(pages), "ocr_used": False}


def _gemini_ocr_pdf(path: Path) -> str:
    """gemini cli를 사용하여 PDF에서 텍스트 추출 (Tesseract fallback용)"""
    import subprocess
    
    # 20MB 제한이 있으므로 파일 크기 체크
    if path.stat().st_size > 20 * 1024 * 1024:
        logger.warning(f"Gemini OCR 건너뜀 (20MB 초과): {path.name}")
        return ""

    # D:\rag_source는 워크스페이스 밖이므로 --include-directories 필요
    # SOURCE_ROOT가 유동적일 수 있으므로 부모 디렉토리를 포함시킴
    source_parent = str(path.parent.parent) if "rag_source" in str(path) else str(path.parent)
    
    cmd = [
        "gemini",
        "--include-directories", "D:\\rag_source", # 명시적으로 D:\rag_source 추가
        "-m", "flash", # 경량 모델 (flash-lite 또는 flash)
        "-p", f"Extract all text from the PDF file at '{path}'. Output only the extracted text and nothing else. If the file is a scan, use your OCR capabilities. Do not include any other commentary.",
        "-y", # YOLO mode (auto-approve read_file)
        "-o", "text" # 텍스트 출력 형식
    ]
    try:
        # non-interactive 모드로 호출
        result = subprocess.run(cmd, capture_output=True, text=True, check=True, encoding='utf-8')
        # YOLO 모드 메시지 등 노이즈 제거 (stdout에서 실제 텍스트만 추출)
        stdout = result.stdout.strip()
        # "YOLO mode is enabled..." 등의 안내 메시지가 포함될 수 있으므로 필터링 시도
        lines = stdout.splitlines()
        clean_lines = []
        skip_patterns = ["YOLO mode", "Loaded cached credentials", "I will read"]
        for line in lines:
            if any(p in line for p in skip_patterns):
                continue
            clean_lines.append(line)
        return "\n".join(clean_lines).strip()
    except Exception as e:
        logger.warning(f"Gemini OCR 실패 ({path.name}): {e}")
        return ""


def _ocr_pdf(path: Path) -> tuple[str, list[str]]:
    """PyMuPDF + Tesseract OCR로 스캔 PDF에서 텍스트 추출. 페이지 단위 병렬 처리.

    Tesseract가 설치되지 않으면 빈 결과 반환.
    """
    try:
        import fitz
    except ImportError:
        logger.warning("OCR 불가: PyMuPDF(fitz)가 설치되지 않음")
        return "", []

    tessdata = Path(__file__).parent.parent / "tessdata"
    if not tessdata.exists() or not list(tessdata.glob("*.traineddata")):
        return "", []

    try:
        doc = fitz.open(str(path))
        page_count = len(doc)
        doc.close()
    except Exception as e:
        logger.warning("OCR 실패 - PDF 열기 오류 (%s): %s", path.name, e)
        return "", []

    tessdata_str = str(tessdata)
    path_str = str(path)

    def _ocr_page(page_num: int) -> str:
        """단일 페이지 OCR (스레드 워커용). Tesseract는 GIL을 해제하므로 병렬 효과 있음."""
        try:
            import fitz as _fitz
            d = _fitz.open(path_str)
            page = d[page_num]
            tp = page.get_textpage_ocr(language="kor+eng", dpi=300, tessdata=tessdata_str)
            text = page.get_text(textpage=tp)
            d.close()
            return text
        except Exception as exc:
            logger.warning("페이지 %d OCR 실패 (%s): %s", page_num, path_str, exc)
            return ""

    from src.config import OCR_WORKERS
    try:
        with ThreadPoolExecutor(max_workers=OCR_WORKERS) as executor:
            pages = list(executor.map(_ocr_page, range(page_count)))
    except Exception as e:
        logger.warning("OCR 실패 (%s): %s", path.name, e)
        return "", []

    text = "\n".join(pages)
    # OCR 결과가 너무 짧거나 의미 없는 문자만 있으면 실패로 간주
    meaningful = sum(1 for c in text if c.isalnum() or c in "가-힣")
    if meaningful < 100:
        logger.warning("OCR 결과 품질 부족 (%s): %d meaningful chars", path.name, meaningful)
        return "", []

    return text, pages


def _load_markdown(path: Path) -> dict:
    """Markdown 파일(.md) 텍스트 로드.

    반환: {"text": str}
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        logger.info("Markdown 로드: %s (%d chars)", path.name, len(text))
        return {"text": text.strip()}
    except Exception as e:
        logger.warning("Markdown 로드 실패 (%s): %s", path.name, e)
        return {"text": ""}


def _load_with_markitdown(path: Path) -> dict:
    """MarkItDown으로 DOCX/PPTX/XLSX → Markdown 변환.

    반환: {"text": str}
    """
    try:
        result = _markitdown.convert(str(path))
        text = result.text_content or ""
        # base64 인라인 이미지 제거 (DOCX 내 이미지 → 불필요한 토큰 낭비)
        text = re.sub(r"!\[.*?\]\(data:image/[^)]+\)", "", text)
        logger.info("MarkItDown 변환 완료: %s (%d chars)", path.name, len(text))
        return {"text": text.strip()}
    except Exception as e:
        logger.warning("MarkItDown 변환 실패 (%s): %s", path.name, e)
        return {"text": ""}


def load_document(path: Path) -> dict:
    """확장자 판별 후 적절한 로더 호출.

    반환: {"text": str, "format": str, ...}
    """
    path = Path(path)
    ext = path.suffix.lower()

    if ext not in SUPPORTED_EXTENSIONS:
        raise ValueError(
            f"미지원 확장자: {ext} (지원: {', '.join(sorted(SUPPORTED_EXTENSIONS))})"
        )

    logger.info("문서 로드: %s (%s)", path.name, ext)
    if ext == ".pdf":
        result = load_pdf(path)
    elif ext == ".md":
        result = _load_markdown(path)
    else:
        # DOCX/PPTX/XLSX → MarkItDown (구조 보존 Markdown)
        result = _load_with_markitdown(path)
    result["format"] = ext.lstrip(".")
    result["path"] = str(path)
    return result
