import json
import os
from collections.abc import Callable
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from uuid import UUID

if os.name == "nt":
    import msvcrt
else:
    import fcntl


_thread_lock = Lock()


class Conflict(Exception):
    """The message identifier has already been used with different content."""


@contextmanager
def _exclusive(path: Path):
    """Serialize read-modify-write cycles across threads and local workers."""
    with _thread_lock, path.open("a+b") as handle:
        if os.name == "nt":
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def _publish(path: Path, payload: bytes) -> None:
    """Expose a complete file in one rename on the same filesystem."""
    handle = NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(handle.name)
    try:
        with handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


class Storage:
    def __init__(self, root: Path, on_created: Callable[[], None] | None = None):
        self.on_created = on_created
        self.root = root
        self.messages = root / "messages"
        self.registry = root / "processed_ids.json"

    def _read_registry(self) -> dict[str, str]:
        try:
            content = self.registry.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        try:
            entries = json.loads(content)
            if isinstance(entries, dict) and all(
                str(UUID(key)) == key
                and isinstance(value, str)
                and len(value) == 64
                and set(value) <= set("0123456789abcdef")
                for key, value in entries.items()
            ):
                return entries
        except ValueError:
            pass
        raise OSError("Invalid message registry")

    def available(self) -> bool:
        """Check storage and creation permissions without touching persistent state."""
        try:
            for directory in (self.root, self.messages):
                while not directory.exists():
                    if directory.is_symlink() or directory == directory.parent:
                        return False
                    directory = directory.parent
                if not directory.is_dir() or not os.access(directory, os.R_OK | os.W_OK | os.X_OK):
                    return False
            for path in (self.registry, self.root / ".write.lock"):
                if path.exists() and (not path.is_file() or not os.access(path, os.R_OK | os.W_OK)):
                    return False
            return all((self.messages / f"{key}.txt").is_file() for key in self._read_registry())
        except (OSError, UnicodeError):
            return False

    def save(self, message_id: UUID, text: str) -> str:
        """Reconcile a complete orphan left by interruption before registry commit."""
        key = str(message_id)
        path = self.messages / f"{key}.txt"
        payload = text.encode("utf-8")
        digest = sha256(payload).hexdigest()
        self.messages.mkdir(parents=True, exist_ok=True)
        with _exclusive(self.root / ".write.lock"):
            entries = self._read_registry()
            if key in entries:
                if entries[key] != digest:
                    raise Conflict
                if path.read_bytes() != payload:
                    raise OSError("Inconsistent message storage")
                return "duplicate"

            if path.exists():
                if path.read_bytes() != payload:
                    raise Conflict
                outcome = "duplicate"
            else:
                _publish(path, payload)
                if self.on_created:
                    self.on_created()
                outcome = "created"
            entries[key] = digest
            _publish(self.registry, json.dumps(entries, sort_keys=True).encode("utf-8"))
            return outcome
