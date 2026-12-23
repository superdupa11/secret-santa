"""The saved draw, so the question relay and "send again" keep working after a restart.

The file is scrambled (zlib, then base64) so opening it by accident doesn't spoil the matches. It
isn't encrypted: anyone who sets out to decode it can.
"""

from __future__ import annotations

import base64
import json
import os
import tempfile
import time
import zlib
from pathlib import Path

HEADER = "# Secret Santa draw. Scrambled so a glance doesn't spoil the matches; it isn't encrypted.\n"


class Store:
    def __init__(self, path: Path | None):
        self.path = path  # None keeps nothing on disk (tests, dry runs)

    def load(self) -> dict:
        if self.path is None or not self.path.is_file():
            return {}
        try:
            body = "".join(line for line in self.path.read_text().splitlines() if not line.startswith("#"))
            data = json.loads(zlib.decompress(base64.b64decode(body)))
            if not isinstance(data, dict):
                raise ValueError("not a dict")
            return data
        except (ValueError, zlib.error, OSError):
            aside = self.path.with_name(f"{self.path.name}.unreadable-{int(time.time())}")
            os.replace(self.path, aside)
            print(f"Couldn't read the saved draw, so it was moved to {aside} and the app starts empty.", flush=True)
            return {}

    def save(self, data: dict) -> None:
        if self.path is None:
            return
        scrambled = base64.encodebytes(zlib.compress(json.dumps(data).encode())).decode()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".state-")  # created mode 600
        try:
            with os.fdopen(fd, "w") as f:
                f.write(HEADER + scrambled)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
