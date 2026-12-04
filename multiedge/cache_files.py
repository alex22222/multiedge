"""Publish complete cache files without exposing in-progress writes."""
import os
from pathlib import Path
import tempfile


def atomic_write(path, payload, *, write_once=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".snapshot-", delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(payload)
            output.close()
            if write_once:
                try:
                    os.link(temporary, path)
                except FileExistsError:
                    if path.read_bytes() != payload:
                        raise ValueError(f"immutable cache content mismatch: {path.name}")
            else:
                os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
