"""Read private Music3 output. Neither paths nor audio travel over MCP."""
import hashlib
import json
import os
from pathlib import Path

from .artifacts import ArtifactError


def directory():
    root = Path(os.environ.get("MUSIC3_HANDOFF_DIR", ""))
    if not root.is_absolute() or not root.is_dir():
        raise ArtifactError("music3 handoff unavailable")
    return root.resolve()


def ready():
    try:
        directory()
        return True
    except (OSError, ArtifactError):
        return False


def scope(caller, project, request):
    fields = [(caller or {}).get("organization_id"), (caller or {}).get("user_id"), project, request]
    if not all(isinstance(v, str) and v and "\x00" not in v for v in fields):
        raise ArtifactError("invalid music3 identity")
    return hashlib.sha256("\x00".join(fields).encode()).hexdigest()


def read_output(key, response=None):
    root = directory()
    folder = root / key
    try:
        def read(name, limit):
            path = folder / name
            if path.resolve() != path or not path.is_file() or path.stat().st_size > limit:
                raise ValueError
            with path.open("rb") as stream:
                return stream.read(limit + 1)

        receipt = json.loads(read("receipt.json", 4096))
        if (not isinstance(receipt, dict) or receipt.get("scope") != key
                or not isinstance(receipt.get("task_id"), str) or not receipt["task_id"]):
            raise ValueError
        if response is not None and any(
            response.get(k) != receipt[k] for k in ("task_id", "audio_sha256", "audio_bytes")
        ):
            raise ValueError
        wav = read("audio.wav", 128 << 20)
        if (not wav or len(wav) > 128 << 20 or len(wav) != receipt["audio_bytes"]
                or hashlib.sha256(wav).hexdigest() != receipt["audio_sha256"]):
            raise ValueError
        return wav, receipt
    except (KeyError, OSError, RuntimeError, ValueError):
        raise ArtifactError("invalid music3 handoff") from None
