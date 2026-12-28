import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from live_stream_catalog.models import Channel


def load_channels_file(path: Path, default_resolution: str = "best") -> list[Channel]:
    if not path.exists():
        return []

    raw = json.loads(path.read_text(encoding="utf-8"))
    return [Channel.from_dict(item, default_resolution=default_resolution) for item in raw]


class JsonSizeLimitExceeded(ValueError):
    """The encoded private snapshot cannot be read back within its size limit."""


def write_json_atomic(
    path: Path, payload: list[dict] | dict, *, private_max_bytes: int | None = None
) -> None:
    # Public artifacts retain their stable pretty-printed representation.
    compact = None
    if private_max_bytes is not None:
        compact = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(compact) > private_max_bytes:
            raise JsonSizeLimitExceeded("Private JSON exceeds its configured safety limit")

    path.parent.mkdir(parents=True, exist_ok=True)

    temp_path: Path | None = None
    try:
        with NamedTemporaryFile(
            "w" if compact is None else "wb",
            delete=False,
            encoding="utf-8" if compact is None else None,
            dir=path.parent,
        ) as tmp:
            temp_path = Path(tmp.name)
            if compact is None:
                json.dump(payload, tmp, ensure_ascii=False, indent=2)
            else:
                tmp.write(compact)
            tmp.flush()
            os.fsync(tmp.fileno())
        temp_path.replace(path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
