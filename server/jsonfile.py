"""saving and loading the server's json files

save() writes a temp file and swaps it in, so a crash (or a power cut) can't leave half a
file. load() gives None for a missing file, and moves a broken one aside (.bad) instead of
letting the next save overwrite it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def save(path: Path, data: Any) -> bool:
    """False (and printed) if it couldn't be saved. the server keeps going from memory."""
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(path)
        return True
    except OSError as err:
        print(f"couldn't save {path.name} ({err})")
        return False


def load(path: Path) -> Any:
    """what's in the file, or None if there's no file (or it was broken and got moved aside)."""
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as err:
        set_aside(path, err)
        return None


def set_aside(path: Path, err: Exception) -> None:
    """for a file that read fine but made no sense: keep it as .bad, start empty."""
    print(f"can't use {path.name} ({err}), starting empty")
    try:
        path.replace(path.with_suffix(path.suffix + ".bad"))
    except OSError:
        pass
