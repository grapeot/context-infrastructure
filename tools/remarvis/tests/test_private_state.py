import json
import os
from pathlib import Path
import stat
from types import SimpleNamespace
import pytest

from tools.remarvis.private_state import (
    AlreadyRunningError,
    cache_root,
    ensure_private_file,
    exclusive_lock,
    private_dir,
    state_root,
    verify_private_file,
    write_private_json,
)


def test_state_and_cache_layout_aligns_with_private_backup_exclusion(tmp_path):
    assert state_root(tmp_path) == tmp_path / "contexts/memory/remarvis"
    assert cache_root(tmp_path) == tmp_path / "contexts/memory/remarvis/.cache"
    assert cache_root(tmp_path).name == ".cache"


def test_private_dir_and_atomic_json_roundtrip(tmp_path):
    state = state_root(tmp_path)
    folder = private_dir(state / "moves", create=True)
    assert folder.is_dir()
    receipt = write_private_json(folder / "receipt.json", {"status": "planned", "items": 2})
    assert json.loads(receipt.read_text(encoding="utf-8")) == {"status": "planned", "items": 2}
    assert verify_private_file(receipt) == receipt


def test_non_blocking_exclusive_lock_rejects_second_writer_and_releases(tmp_path):
    lock_file = state_root(tmp_path) / "refresh.lock"
    with exclusive_lock(lock_file):
        with pytest.raises(AlreadyRunningError):
            with exclusive_lock(lock_file):
                pass
        with pytest.raises(BlockingIOError):
            with exclusive_lock(lock_file):
                pass
    with exclusive_lock(lock_file):
        assert lock_file.is_file()


def test_hardlinked_private_file_is_rejected(tmp_path):
    original = ensure_private_file(tmp_path / "private/index.sqlite3")
    alias = tmp_path / "private/alias.sqlite3"
    os.link(original, alias)
    with pytest.raises(PermissionError, match="hard links"):
        verify_private_file(original)


def test_symlink_is_rejected_when_supported(tmp_path):
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    link = tmp_path / "linked.json"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("Symlink privilege not enabled for current Windows account")
    with pytest.raises(PermissionError, match="linked path"):
        verify_private_file(link)


def test_posix_permission_and_uid_guards_enforce_ubuntu_rules(tmp_path, monkeypatch):
    folder = tmp_path / "posix_dir"
    folder.mkdir()
    file_path = folder / "secret.json"
    file_path.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(Path, "lstat", lambda self: SimpleNamespace(
        st_mode=(stat.S_IFDIR | 0o755) if self == folder else (stat.S_IFREG | 0o644),
        st_uid=1000,
        st_nlink=1,
    ))
    with pytest.raises(PermissionError, match="0700"):
        private_dir(folder, os_name="posix", getuid=lambda: 1000)
    with pytest.raises(PermissionError, match="group/other"):
        verify_private_file(file_path, os_name="posix", getuid=lambda: 1000)

    monkeypatch.setattr(Path, "lstat", lambda self: SimpleNamespace(
        st_mode=(stat.S_IFDIR | 0o700) if self == folder else (stat.S_IFREG | 0o600),
        st_uid=999,
        st_nlink=1,
    ))
    with pytest.raises(PermissionError, match="owned"):
        private_dir(folder, os_name="posix", getuid=lambda: 1000)
    with pytest.raises(PermissionError, match="owned"):
        verify_private_file(file_path, os_name="posix", getuid=lambda: 1000)

    monkeypatch.setattr(Path, "lstat", lambda self: SimpleNamespace(
        st_mode=(stat.S_IFDIR | 0o700) if self == folder else (stat.S_IFREG | 0o600),
        st_uid=1000,
        st_nlink=1,
    ))
    assert private_dir(folder, os_name="posix", getuid=lambda: 1000) == folder
    assert verify_private_file(file_path, os_name="posix", getuid=lambda: 1000) == file_path
