"""CLI entry for Remarvis: read-only indexing, full-text search, duplicate audit, and move preview."""

import argparse
import json
from pathlib import Path, PureWindowsPath
import sys

from .index import audit_index, index_directory, search_index
from .private_state import is_linked

DEFAULT_WORKSPACE = Path(__file__).resolve().parents[2]


def admitted(root, value):
    if not isinstance(value, str) or not value or value.startswith(("/", "\\")):
        raise ValueError(f"Expected a relative path: {value}")
    win = PureWindowsPath(value)
    if win.is_absolute() or win.anchor or win.drive or ".." in win.parts:
        raise ValueError(f"Expected a relative path: {value}")
    relative = Path(value)
    if relative.is_absolute() or relative.anchor or not relative.parts or ".." in relative.parts:
        raise ValueError(f"Expected a relative path: {value}")
    path = root
    for component in relative.parts:
        path /= component
        if is_linked(path):
            raise ValueError(f"Linked path: {value}")
    return path


def preview(root, folder, files):
    target = admitted(root, folder)
    for parent in (target, *target.parents):
        if parent.exists() and not parent.is_dir():
            raise ValueError(f"Destination parent is not a directory: {parent}")
        if parent == root:
            break
    rows = []
    for value in dict.fromkeys(files):
        source = admitted(root, value)
        destination = target / source.name
        row = dict(
            source=str(source.relative_to(root)),
            destination=str(destination.relative_to(root)),
        )
        if not source.is_file():
            row["status"] = "missing_or_not_regular"
        elif source == destination:
            row["status"] = "unchanged"
        elif destination.exists() or destination.is_symlink():
            row["status"] = "destination_exists"
        else:
            row["status"] = "planned"
        rows.append(row)
    counts = {}
    for row in rows:
        key = row["destination"].casefold()
        counts[key] = counts.get(key, 0) + 1
    for row in rows:
        if row["status"] == "planned" and counts[row["destination"].casefold()] > 1:
            row["status"] = "duplicate_destination"
    return rows


def _ensure_utf8_stdout() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_index = subparsers.add_parser("index", help="Incrementally index a read-only document directory")
    p_index.add_argument("--root", type=Path, required=True, help="Directory to scan read-only")
    p_index.add_argument("--workspace", type=Path, default=DEFAULT_WORKSPACE, help="Context Infrastructure root")

    p_search = subparsers.add_parser("search", help="Search the local Remarvis FTS5 index")
    p_search.add_argument("query", help="Literal keyword or phrase (supports CJK and short 1-2 char terms)")
    p_search.add_argument("--limit", type=int, default=20, help="Maximum hits to return (1..200)")
    p_search.add_argument("--ext", default=None, help="Filter by extension, e.g. .pdf or docx")
    p_search.add_argument("--path-prefix", default=None, help="Filter by relative path prefix")
    p_search.add_argument("--workspace", type=Path, default=DEFAULT_WORKSPACE, help="Context Infrastructure root")

    p_audit = subparsers.add_parser("audit", help="Report index stats, failures, top directories, and exact duplicates")
    p_audit.add_argument("--top-dirs", type=int, default=10, help="Number of largest top-level directories to report")
    p_audit.add_argument("--workspace", type=Path, default=DEFAULT_WORKSPACE, help="Context Infrastructure root")

    p_preview = subparsers.add_parser("preview", help="Read-only move plan preview for explicitly selected files")
    p_preview.add_argument("--root", type=Path, required=True)
    p_preview.add_argument("--into", required=True, help="Destination directory relative to root")
    p_preview.add_argument("files", nargs="+", help="Selected files relative to root")

    return parser


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdout()
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "index":
            root = args.root.resolve(strict=True)
            if not root.is_dir() or root in (Path(root.anchor), Path.home()):
                raise ValueError("Select a specific document directory")
            payload = index_directory(root, args.workspace)
        elif args.command == "search":
            hits = search_index(
                args.workspace,
                args.query,
                limit=args.limit,
                ext=args.ext,
                path_prefix=args.path_prefix,
            )
            payload = {"query": args.query, "count": len(hits), "hits": hits}
        elif args.command == "audit":
            payload = audit_index(args.workspace, top_dirs=args.top_dirs)
        elif args.command == "preview":
            root = args.root.resolve(strict=True)
            if not root.is_dir() or root in (Path(root.anchor), Path.home()):
                raise ValueError("Select a specific document directory")
            rows = preview(root, args.into, args.files)
            payload = {"root": str(root), "operation": "move", "items": rows}
        else:
            parser.error(f"Unknown command: {args.command}")
    except (OSError, ValueError) as error:
        parser.error(str(error))

    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
