"""Cross-process file locking for single-run and single-tray-instance guards."""

import os
from pathlib import Path


class RunLock:
    """Non-blocking OS advisory/mandatory file lock released automatically on exit."""

    def __init__(
        self,
        lock_path,
        message="Another SSH-Sync run is already in progress.",
    ):
        self.lock_path = Path(lock_path)
        self.message = message
        self._fd = None

    def acquire(self):
        """Acquire the lock or raise RuntimeError if it is already held."""
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise RuntimeError(self.message) from exc
        self._fd = fd
        return self

    def release(self):
        """Release the lock and close the underlying file descriptor."""
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def __enter__(self):
        return self.acquire()

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()
