"""Private state, permission invariants, and non-blocking locks across Ubuntu and Windows."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat
import tempfile


class AlreadyRunningError(BlockingIOError):
    """Another local Remarvis writer already holds the state lock."""


def is_linked(path: Path) -> bool:
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def require_unlinked(path: Path) -> Path:
    if is_linked(path):
        raise PermissionError(f"Refusing linked path: {path}")
    return path


def state_root(workspace: Path) -> Path:
    return Path(workspace) / "contexts/memory/remarvis"


def cache_root(workspace: Path) -> Path:
    # Matches tools.private_backup EXCLUDED_DIRS ('.cache') so derived indexes stay out of restic backups.
    return state_root(workspace) / ".cache"


def private_umask() -> int:
    return os.umask(0o077) if os.name == "posix" else 0


def _verify_posix_dir(path: Path, info: os.stat_result, *, getuid=None) -> None:
    uid = (os.getuid if getuid is None else getuid)()
    if info.st_uid != uid:
        raise PermissionError(f"Directory is not owned by current user: {path}")
    if stat.S_IMODE(info.st_mode) != 0o700:
        raise PermissionError(f"Directory permissions must be 0700: {path}")


def _verify_posix_file(path: Path, info: os.stat_result, *, getuid=None) -> None:
    uid = (os.getuid if getuid is None else getuid)()
    if info.st_uid != uid:
        raise PermissionError(f"File is not owned by current user: {path}")
    if info.st_nlink != 1:
        raise PermissionError(f"Private file must not have extra hard links: {path}")
    if info.st_mode & 0o077:
        raise PermissionError(f"Private file permissions must not grant group/other access: {path}")


def private_dir(path: Path, *, create: bool = False, os_name: str | None = None, getuid=None) -> Path:
    """Verify (and optionally create) an unlinked private directory (0700 on POSIX)."""
    target = Path(path)
    runtime_os = os.name if os_name is None else os_name
    require_unlinked(target)

    if create:
        missing = []
        cursor = target
        while not cursor.exists() and not is_linked(cursor):
            missing.append(cursor)
            if cursor.parent == cursor:
                break
            cursor = cursor.parent
        require_unlinked(cursor)
        for directory in reversed(missing):
            require_unlinked(directory)
            directory.mkdir(mode=0o700, exist_ok=True)
            if runtime_os == "posix":
                os.chmod(directory, 0o700)

    require_unlinked(target)
    info = target.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError(f"Expected a directory: {target}")
    if runtime_os == "posix":
        _verify_posix_dir(target, info, getuid=getuid)
    return target


def verify_private_file(
    path: Path,
    *,
    allow_missing: bool = False,
    os_name: str | None = None,
    getuid=None,
) -> Path:
    """Verify an unlinked regular private file (0600, uid match, nlink==1 on POSIX)."""
    target = Path(path)
    runtime_os = os.name if os_name is None else os_name
    require_unlinked(target)
    if not target.exists():
        if allow_missing:
            return target
        raise FileNotFoundError(target)
    info = target.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise PermissionError(f"Expected a regular file: {target}")
    if runtime_os == "posix":
        _verify_posix_file(target, info, getuid=getuid)
    elif info.st_nlink > 1:
        raise PermissionError(f"Private file must not have extra hard links: {target}")
    return target


def ensure_private_file(path: Path, *, os_name: str | None = None, getuid=None) -> Path:
    """Create an empty 0600 regular file if absent, then verify private-file invariants."""
    target = Path(path)
    private_dir(target.parent, create=True, os_name=os_name, getuid=getuid)
    require_unlinked(target)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags, 0o600)
    except FileExistsError:
        pass
    else:
        try:
            if (os.name if os_name is None else os_name) == "posix":
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
    return verify_private_file(target, os_name=os_name, getuid=getuid)


def write_private_json(path: Path, payload, *, os_name: str | None = None, getuid=None) -> Path:
    """Atomically write UTF-8 JSON into a verified private directory without exposing partial state."""
    target = Path(path)
    runtime_os = os.name if os_name is None else os_name
    folder = private_dir(target.parent, create=True, os_name=runtime_os, getuid=getuid)
    require_unlinked(target)
    if target.exists():
        verify_private_file(target, os_name=runtime_os, getuid=getuid)
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, raw_temp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=folder)
    temp = Path(raw_temp)
    try:
        if runtime_os == "posix":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        require_unlinked(target)
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)
    return verify_private_file(target, os_name=runtime_os, getuid=getuid)


@contextmanager
def exclusive_lock(lock_path: Path, *, os_name: str | None = None, getuid=None):
    """Acquire a non-blocking exclusive lock (fcntl.flock on Ubuntu, msvcrt.locking on Windows)."""
    target = ensure_private_file(lock_path, os_name=os_name, getuid=getuid)
    runtime_os = os.name if os_name is None else os_name
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(target, flags, 0o600)
    locked = False
    try:
        if runtime_os == "posix":
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise AlreadyRunningError(f"Lock already held: {target}") from exc
            locked = True
        elif runtime_os == "nt":
            import msvcrt

            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise AlreadyRunningError(f"Lock already held: {target}") from exc
            locked = True
        else:
            raise RuntimeError(f"Unsupported OS for file locking: {runtime_os}")
        yield target
    finally:
        try:
            if locked:
                if runtime_os == "posix":
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
                elif runtime_os == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)
