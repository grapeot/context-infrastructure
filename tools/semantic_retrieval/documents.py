"""Explicit document allowlists; never scan whole memory trees, credentials or backups."""
import json
import os
from pathlib import Path

CATEGORIES = {'memory', 'research', 'project'}
DENIED = {'.git', '.venv', '.model-venv', 'node_modules', 'vendor', '__pycache__',
          '.cache', 'private_backup', 'semantic_search', 'backups', 'credentials',
          'secrets', '.local-runs', 'observations', 'tasks', 'imports', 'tmp'}
EXTENSIONS = {'.md', '.mdc', '.rst'}


def registry_path(workspace):
    return workspace / 'contexts/memory/chat_context/semantic_search/document-sources.json'


def document_catalog(workspace, source=None, include_disabled=False):
    registry = registry_path(workspace)
    if not registry.is_file() or source and source not in CATEGORIES:
        return {}
    config = json.loads(registry.read_text())
    if not config.get('enabled') and not include_disabled:
        return {}
    catalog = {}
    for entry in config.get('sources', []):
        category = entry['source']
        if category not in CATEGORIES:
            raise ValueError('Unknown document source category')
        if source and source != category:
            continue
        supplied_root = Path(entry['root'])
        root = supplied_root.resolve()
        if not supplied_root.is_absolute() or root in (Path('/'), Path.home(), Path.home().parent) or supplied_root.is_symlink():
            raise ValueError('Document roots must be explicit project directories')
        if any(part in DENIED - {'tmp'} for part in root.parts):
            continue
        if not root.is_dir():
            continue
        if category == 'memory' and entry.get('directories'):
            raise ValueError('Memory sources must be individually selected files')

        def relative_path(value):
            relative = Path(value)
            if relative.is_absolute() or '..' in relative.parts or not relative.parts:
                raise ValueError('Document selection escapes its registered project')
            return root / relative

        def add(path):
            if path.is_symlink() or path.suffix.lower() not in EXTENSIONS:
                return
            resolved = path.resolve()
            if not resolved.is_relative_to(root) or any(part in DENIED for part in resolved.relative_to(root).parts):
                return
            if resolved.is_file():
                catalog[str(resolved)] = category

        for name in entry.get('files', []):
            add(relative_path(name))
        for name in entry.get('directories', []):
            directory = relative_path(name)
            if directory.is_symlink() or not directory.resolve().is_relative_to(root) or any(part in DENIED for part in directory.relative_to(root).parts):
                continue
            # Restrict recursion to the explicitly selected document directory.
            for parent, directories, files in os.walk(directory, followlinks=False):
                directories[:] = sorted(d for d in directories if d not in DENIED and not (Path(parent)/d).is_symlink())
                for filename in sorted(files):
                    add(Path(parent)/filename)
    return catalog
