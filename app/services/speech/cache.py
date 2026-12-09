"""Audio files on disk, one per key, deleted least recently used first when
they pass a size limit. A hit marks its file as used now. Writes go through a
temporary file, so a reader never sees half a file.
"""

import os
import threading
from pathlib import Path


class SpeechCache:
    SUFFIX = ".audio"

    def __init__(self, folder: Path, max_bytes: int) -> None:
        self.folder = folder
        self.max_bytes = max_bytes
        self._lock = threading.Lock()

    def _path(self, key: str) -> Path:
        return self.folder / f"{key}{self.SUFFIX}"

    def get(self, key: str) -> bytes | None:
        path = self._path(key)
        try:
            audio = path.read_bytes()
            os.utime(path)
        except FileNotFoundError:
            return None
        return audio

    def put(self, key: str, audio: bytes) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        path = self._path(key)
        temporary = path.with_name(f"{path.name}.{threading.get_ident()}.tmp")
        try:
            temporary.write_bytes(audio)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        self._evict()

    def _evict(self) -> None:
        with self._lock:
            files = []
            for path in self.folder.glob(f"*{self.SUFFIX}"):
                try:
                    stat = path.stat()
                except FileNotFoundError:
                    continue
                files.append((stat.st_mtime, stat.st_size, path))
            total = sum(size for _, size, _ in files)
            for _, size, path in sorted(files):
                if total <= self.max_bytes:
                    break
                path.unlink(missing_ok=True)
                total -= size
