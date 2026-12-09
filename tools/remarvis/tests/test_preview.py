from pathlib import Path
import pytest

from tools.remarvis.__main__ import admitted, preview


def test_preview_classifies_moves_conflicts_and_leaves_files_unmoved(tmp_path):
    (tmp_path / "inbox").mkdir()
    (tmp_path / "other").mkdir()
    (tmp_path / "archive").mkdir()

    note = tmp_path / "inbox/note.md"
    note.write_text("alpha", encoding="utf-8")
    same = tmp_path / "archive/already.md"
    same.write_text("beta", encoding="utf-8")
    existing_src = tmp_path / "inbox/taken.md"
    existing_src.write_text("src", encoding="utf-8")
    (tmp_path / "archive/taken.md").write_text("dst", encoding="utf-8")
    dup_a = tmp_path / "inbox/report.pdf"
    dup_b = tmp_path / "other/Report.pdf"
    dup_a.write_bytes(b"pdf-a")
    dup_b.write_bytes(b"pdf-b")

    rows = preview(
        tmp_path,
        "archive",
        [
            "inbox/note.md",
            "archive/already.md",
            "inbox/taken.md",
            "inbox/missing.md",
            "inbox/report.pdf",
            "other/Report.pdf",
        ],
    )
    by_source = {Path(row["source"]).as_posix(): row["status"] for row in rows}
    assert by_source == {
        "inbox/note.md": "planned",
        "archive/already.md": "unchanged",
        "inbox/taken.md": "destination_exists",
        "inbox/missing.md": "missing_or_not_regular",
        "inbox/report.pdf": "duplicate_destination",
        "other/Report.pdf": "duplicate_destination",
    }
    assert note.is_file() and not (tmp_path / "archive/note.md").exists()


def test_admitted_rejects_escape_and_absolute_paths(tmp_path):
    for bad in ["../outside.md", r"..\outside.md", "/abs/file.md", r"\abs\file.md", r"C:\abs\file.md", str(tmp_path / "abs.md"), ""]:
        with pytest.raises(ValueError):
            admitted(tmp_path, bad)
