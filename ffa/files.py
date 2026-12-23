"""Writing a cache file that another thread or process may be reading or writing."""

import os
import threading
from pathlib import Path


def write_atomic(path: Path, body: bytes) -> None:
    """Replace `path` with `body` in one step, so nobody ever reads half a file.

    The temporary name is unique to the writing thread. The web app builds two reports at
    once and both refresh the same caches: with one shared name, whoever finished second
    found its file already moved away and failed the build it belonged to.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        temporary.write_bytes(body)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
