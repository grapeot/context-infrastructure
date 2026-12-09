"""Unit tests for Remarvis Phase 1 read-only extraction, FTS5 indexing, search, and duplicate audit."""

import json
from pathlib import Path
import time
import zipfile

import pytest

from tools.remarvis.__main__ import main as cli_main
from tools.remarvis.extractors import extract_document
from tools.remarvis.index import audit_index, index_db_path, index_directory, search_index


def _write_minimal_docx(path: Path, paragraphs: list[str], table_rows: list[list[str]] | None = None) -> None:
    p_xml = "".join(
        f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"
        for text in paragraphs
    )
    tbl_xml = ""
    if table_rows:
        tr_xml = "".join(
            "<w:tr>"
            + "".join(f"<w:tc><w:p><w:r><w:t>{cell}</w:t></w:r></w:p></w:tc>" for cell in row)
            + "</w:tr>"
            for row in table_rows
        )
        tbl_xml = f"<w:tbl>{tr_xml}</w:tbl>"
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{p_xml}{tbl_xml}</w:body>"
        "</w:document>"
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))


def _write_minimal_pdf(path: Path, page_texts: list[str]) -> None:
    """Create a minimal valid multi-page PDF 1.4 file with ASCII text streams (or empty pages for scanned-PDF tests)."""
    objects: list[bytes] = []

    def add_obj(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    catalog_id = add_obj(b"")  # placeholder 1
    pages_id = add_obj(b"")    # placeholder 2
    font_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")

    page_ids: list[int] = []
    for text in page_texts:
        if text:
            escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode("latin-1")
        else:
            stream = b""
        content_id = add_obj(
            f"<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"\nendstream"
        )
        page_id = add_obj(
            (
                f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 612 792] "
                f"/Resources << /Font << /F1 {font_id} 0 R >> >> "
                f"/Contents {content_id} 0 R >>"
            ).encode("ascii")
        )
        page_ids.append(page_id)

    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[catalog_id - 1] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("ascii")
    objects[pages_id - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("ascii")

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for idx, body in enumerate(objects, 1):
        offsets.append(len(out))
        out.extend(f"{idx} 0 obj\n".encode("ascii"))
        out.extend(body)
        out.extend(b"\nendobj\n")

    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    path.write_bytes(bytes(out))


def test_index_search_provenance_and_audit_across_formats(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    docs = tmp_path / "archive_drive"
    (docs / "papers").mkdir(parents=True)
    (docs / "copies").mkdir(parents=True)
    (docs / ".git").mkdir(parents=True)

    # Ignored directory file must never be indexed.
    (docs / ".git/ignored.md").write_text("SECRET_GIT_TOKEN_ONLY", encoding="utf-8")

    # TXT + MD (including Chinese short & long terms)
    note_md = docs / "papers/thesis_notes.md"
    note_md.write_text("第一段介绍研究背景。\n\n第二段讨论量子退火与论文核心结论。\n", encoding="utf-8")

    # Exact duplicate of note_md in another directory
    dup_md = docs / "copies/thesis_notes_backup.md"
    dup_md.write_bytes(note_md.read_bytes())

    # DOCX with paragraphs and a table
    contract_docx = docs / "papers/contract.docx"
    _write_minimal_docx(
        contract_docx,
        ["项目协议总则", "甲方保留本地离线存储权与审计条款。"],
        table_rows=[["条款", "税率"], ["服务费", "6%"]],
    )

    # Multi-page text PDF
    paper_pdf = docs / "papers/experiment.pdf"
    _write_minimal_pdf(paper_pdf, ["Introduction to Context Core", "UniqueKeywordAlpha on page two"])

    # Scanned / blank PDF (no text layer)
    scanned_pdf = docs / "papers/scanned_only.pdf"
    _write_minimal_pdf(scanned_pdf, [""])

    # Corrupted DOCX
    broken_docx = docs / "papers/corrupted.docx"
    broken_docx.write_bytes(b"not a valid zip file")

    stats = index_directory(docs, workspace)
    assert stats["scanned"] == 6
    assert stats["indexed"] == 4
    assert stats["empty_or_scanned"] == 1
    assert stats["failed"] == 1
    assert stats["unchanged"] == 0
    assert stats["removed"] == 0
    assert index_db_path(workspace).is_file()

    # Ignored .git content must not appear.
    assert search_index(workspace, "SECRET_GIT_TOKEN_ONLY") == []

    # PDF page provenance (3+ char trigram FTS5)
    pdf_hits = search_index(workspace, "UniqueKeywordAlpha")
    assert len(pdf_hits) == 1
    assert pdf_hits[0]["rel_path"] == "papers/experiment.pdf"
    assert pdf_hits[0]["locator"] == "page:2"

    # DOCX paragraph + table provenance + short 1-2 char Chinese literal search
    docx_hits = search_index(workspace, "离线存储权")
    assert len(docx_hits) == 1
    assert docx_hits[0]["rel_path"] == "papers/contract.docx"
    assert docx_hits[0]["locator"] == "para:2"

    short_hits = search_index(workspace, "税率", ext=".docx")
    assert len(short_hits) == 1
    assert short_hits[0]["locator"] == "table:3"

    short_cn = search_index(workspace, "论文", path_prefix="papers/")
    assert len(short_cn) == 1
    assert short_cn[0]["rel_path"] == "papers/thesis_notes.md"
    assert short_cn[0]["locator"] == "para:2"

    # Audit reports exact duplicates + explicit non-ok states
    report = audit_index(workspace)
    assert report["total_files"] == 6
    assert report["by_status"] == {"ok": 4, "empty_or_scanned": 1, "extract_failed": 1}
    assert report["duplicate_group_count"] == 1
    dup_group = report["duplicate_groups"][0]
    assert dup_group["count"] == 2
    assert dup_group["wasted_bytes"] == note_md.stat().st_size
    assert {Path(p).name for p in dup_group["paths"]} == {"thesis_notes.md", "thesis_notes_backup.md"}
    non_ok = {Path(item["abs_path"]).name: item["status"] for item in report["non_ok_documents"]}
    assert non_ok == {"scanned_only.pdf": "empty_or_scanned", "corrupted.docx": "extract_failed"}


def test_incremental_update_edit_rename_and_delete(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    docs = tmp_path / "docs"
    docs.mkdir()

    a = docs / "alpha.txt"
    b = docs / "beta.md"
    a.write_text("initial alpha phrase", encoding="utf-8")
    b.write_text("beta unique content", encoding="utf-8")

    first = index_directory(docs, workspace)
    assert first["indexed"] == 2
    assert first["unchanged"] == 0

    # Second run without changes should skip everything.
    second = index_directory(docs, workspace)
    assert second["indexed"] == 0
    assert second["unchanged"] == 2
    assert second["removed"] == 0

    # Edit alpha, rename beta -> gamma, ensure mtime/size changes.
    time.sleep(0.02)
    a.write_text("updated alpha phrase with extra details", encoding="utf-8")
    gamma = docs / "gamma.md"
    b.rename(gamma)

    third = index_directory(docs, workspace)
    assert third["indexed"] == 2  # alpha updated + gamma added
    assert third["removed"] == 1  # beta removed

    assert search_index(workspace, "initial alpha") == []
    hits_alpha = search_index(workspace, "updated alpha")
    assert len(hits_alpha) == 1 and hits_alpha[0]["rel_path"] == "alpha.txt"
    hits_gamma = search_index(workspace, "beta unique")
    assert len(hits_gamma) == 1 and hits_gamma[0]["rel_path"] == "gamma.md"

    # Delete gamma and verify removal.
    gamma.unlink()
    fourth = index_directory(docs, workspace)
    assert fourth["removed"] == 1
    assert search_index(workspace, "beta unique") == []


def test_cli_index_search_audit_smoke(tmp_path, capsys):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    docs = tmp_path / "corpus"
    docs.mkdir()
    (docs / "memo.md").write_text("Context Core 检索验证测试片段", encoding="utf-8")

    assert cli_main(["index", "--root", str(docs), "--workspace", str(workspace)]) == 0
    idx_out = json.loads(capsys.readouterr().out)
    assert idx_out["indexed"] == 1

    assert cli_main(["search", "检索验证", "--workspace", str(workspace)]) == 0
    search_out = json.loads(capsys.readouterr().out)
    assert search_out["count"] == 1
    assert search_out["hits"][0]["rel_path"] == "memo.md"

    assert cli_main(["audit", "--workspace", str(workspace)]) == 0
    audit_out = json.loads(capsys.readouterr().out)
    assert audit_out["total_files"] == 1


def test_extract_document_rejects_binary_null_bytes_in_txt(tmp_path):
    bad = tmp_path / "fake.txt"
    bad.write_bytes(b"hello\x00world")
    res = extract_document(bad)
    assert res.status == "extract_failed"
    assert res.error == "binary_null_bytes_detected"
