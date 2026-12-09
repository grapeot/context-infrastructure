"""Read-only document text extraction with explicit provenance and failure states."""

from dataclasses import dataclass
from pathlib import Path
import stat
import xml.etree.ElementTree as ET
import zipfile

from .private_state import require_unlinked

TEXT_EXTENSIONS = frozenset({".txt", ".md", ".markdown", ".rst"})
DOCX_EXTENSIONS = frozenset({".docx"})
PDF_EXTENSIONS = frozenset({".pdf"})
SUPPORTED_EXTENSIONS = TEXT_EXTENSIONS | DOCX_EXTENSIONS | PDF_EXTENSIONS

_WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_MAX_CHUNK_CHARS = 1200


@dataclass(frozen=True)
class ExtractedUnit:
    ordinal: int
    locator: str
    text: str


@dataclass(frozen=True)
class ExtractResult:
    status: str  # "ok" | "empty_or_scanned" | "extract_failed" | "unsupported"
    units: tuple[ExtractedUnit, ...]
    extractor: str
    error: str | None = None


def _split_long_text(text: str, max_chars: int = _MAX_CHUNK_CHARS) -> list[str]:
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]
    parts: list[str] = []
    start = 0
    while start < len(cleaned):
        end = min(len(cleaned), start + max_chars)
        if end < len(cleaned):
            # Prefer breaking on newline or space near the boundary.
            split_at = max(cleaned.rfind("\n", start, end), cleaned.rfind(" ", start, end))
            if split_at > start + max_chars // 2:
                end = split_at
        piece = cleaned[start:end].strip()
        if piece:
            parts.append(piece)
        start = end
    return parts


def _decode_text_bytes(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _extract_plain_text(path: Path) -> ExtractResult:
    raw = path.read_bytes()
    if b"\x00" in raw[:4096]:
        return ExtractResult(
            status="extract_failed",
            units=(),
            extractor="plain_text",
            error="binary_null_bytes_detected",
        )
    content = _decode_text_bytes(raw).replace("\r\n", "\n").replace("\r", "\n")
    paragraphs = [block.strip() for block in content.split("\n\n") if block.strip()]
    units: list[ExtractedUnit] = []
    ordinal = 0
    for para_idx, para in enumerate(paragraphs, 1):
        subparts = _split_long_text(para)
        for sub_idx, piece in enumerate(subparts, 1):
            locator = f"para:{para_idx}" if len(subparts) == 1 else f"para:{para_idx}.{sub_idx}"
            units.append(ExtractedUnit(ordinal=ordinal, locator=locator, text=piece))
            ordinal += 1
    if not units:
        return ExtractResult(status="empty_or_scanned", units=(), extractor="plain_text")
    return ExtractResult(status="ok", units=tuple(units), extractor="plain_text")


def _paragraph_text(elem: ET.Element) -> str:
    parts: list[str] = []
    for node in elem.iter():
        tag = node.tag
        if tag == f"{_WORD_NS}t" and node.text:
            parts.append(node.text)
        elif tag == f"{_WORD_NS}tab":
            parts.append("\t")
        elif tag in (f"{_WORD_NS}br", f"{_WORD_NS}cr"):
            parts.append("\n")
    return "".join(parts).strip()


def _extract_docx(path: Path) -> ExtractResult:
    try:
        with zipfile.ZipFile(path, "r") as zf:
            try:
                xml_bytes = zf.read("word/document.xml")
            except KeyError:
                return ExtractResult(
                    status="extract_failed",
                    units=(),
                    extractor="docx_xml",
                    error="missing_word_document_xml",
                )
    except (zipfile.BadZipFile, OSError) as exc:
        return ExtractResult(
            status="extract_failed",
            units=(),
            extractor="docx_xml",
            error=f"{type(exc).__name__}: {exc}",
        )

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        return ExtractResult(
            status="extract_failed",
            units=(),
            extractor="docx_xml",
            error=f"xml_parse_error: {exc}",
        )

    body = root.find(f"{_WORD_NS}body")
    if body is None:
        return ExtractResult(status="empty_or_scanned", units=(), extractor="docx_xml")

    units: list[ExtractedUnit] = []
    ordinal = 0
    block_idx = 0
    for child in body:
        if child.tag == f"{_WORD_NS}p":
            text = _paragraph_text(child)
            if not text:
                continue
            block_idx += 1
            subparts = _split_long_text(text)
            for sub_idx, piece in enumerate(subparts, 1):
                locator = f"para:{block_idx}" if len(subparts) == 1 else f"para:{block_idx}.{sub_idx}"
                units.append(ExtractedUnit(ordinal=ordinal, locator=locator, text=piece))
                ordinal += 1
        elif child.tag == f"{_WORD_NS}tbl":
            rows_text: list[str] = []
            for row in child.findall(f".//{_WORD_NS}tr"):
                cells = []
                for cell in row.findall(f"./{_WORD_NS}tc"):
                    cell_paras = [_paragraph_text(p) for p in cell.findall(f".//{_WORD_NS}p")]
                    cell_text = " ".join(p for p in cell_paras if p)
                    cells.append(cell_text)
                if any(cells):
                    rows_text.append(" | ".join(cells))
            if rows_text:
                block_idx += 1
                table_text = "\n".join(rows_text)
                subparts = _split_long_text(table_text)
                for sub_idx, piece in enumerate(subparts, 1):
                    locator = f"table:{block_idx}" if len(subparts) == 1 else f"table:{block_idx}.{sub_idx}"
                    units.append(ExtractedUnit(ordinal=ordinal, locator=locator, text=piece))
                    ordinal += 1

    if not units:
        return ExtractResult(status="empty_or_scanned", units=(), extractor="docx_xml")
    return ExtractResult(status="ok", units=tuple(units), extractor="docx_xml")


def _extract_pdf(path: Path) -> ExtractResult:
    try:
        from pypdf import PdfReader
    except ImportError:
        return ExtractResult(
            status="extract_failed",
            units=(),
            extractor="pypdf",
            error="missing_dependency: pypdf is not installed",
        )

    try:
        reader = PdfReader(str(path))
        if reader.is_encrypted:
            return ExtractResult(
                status="extract_failed",
                units=(),
                extractor="pypdf",
                error="encrypted_pdf",
            )
        units: list[ExtractedUnit] = []
        ordinal = 0
        for page_num, page in enumerate(reader.pages, 1):
            raw_text = page.extract_text() or ""
            cleaned = "\n".join(line.rstrip() for line in raw_text.replace("\r\n", "\n").split("\n")).strip()
            if not cleaned:
                continue
            subparts = _split_long_text(cleaned)
            for sub_idx, piece in enumerate(subparts, 1):
                locator = f"page:{page_num}" if len(subparts) == 1 else f"page:{page_num}.{sub_idx}"
                units.append(ExtractedUnit(ordinal=ordinal, locator=locator, text=piece))
                ordinal += 1
    except Exception as exc:
        return ExtractResult(
            status="extract_failed",
            units=(),
            extractor="pypdf",
            error=f"{type(exc).__name__}: {exc}",
        )

    if not units:
        return ExtractResult(status="empty_or_scanned", units=(), extractor="pypdf")
    return ExtractResult(status="ok", units=tuple(units), extractor="pypdf")


def extract_document(path: Path) -> ExtractResult:
    """Read-only extraction of a regular unlinked document with explicit provenance."""
    target = Path(path)
    require_unlinked(target)
    info = target.lstat()
    if not stat.S_ISREG(info.st_mode):
        return ExtractResult(
            status="extract_failed",
            units=(),
            extractor="none",
            error="not_regular_file",
        )

    ext = target.suffix.lower()
    if ext in TEXT_EXTENSIONS:
        try:
            return _extract_plain_text(target)
        except OSError as exc:
            return ExtractResult(
                status="extract_failed",
                units=(),
                extractor="plain_text",
                error=f"{type(exc).__name__}: {exc}",
            )
    if ext in DOCX_EXTENSIONS:
        return _extract_docx(target)
    if ext in PDF_EXTENSIONS:
        return _extract_pdf(target)
    return ExtractResult(
        status="unsupported",
        units=(),
        extractor="none",
        error=f"unsupported_extension: {ext}",
    )
