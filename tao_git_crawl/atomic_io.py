"""Atomic file replacement for outputs the API can read while a crawl is running."""

from __future__ import annotations

import json
import os
import uuid
from contextlib import suppress
from pathlib import Path


def write_json_atomic(path: Path, payload: object, *, if_absent: bool = False) -> None:
    """Publish complete JSON. With if_absent, leave any existing file untouched."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex}")
    try:
        temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        if if_absent:
            # Link the complete file in one operation, even if we cannot stat the destination.
            with suppress(FileExistsError):
                path.hardlink_to(temporary)
        else:
            temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
