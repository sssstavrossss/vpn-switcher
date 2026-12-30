"""Save the app's own state as JSON."""

from __future__ import annotations

import json
import os
from pathlib import Path


def write_json(path: Path, state: dict) -> None:
    """Write a temp file and rename it, so a crash cannot leave half a file."""
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)
