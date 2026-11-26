"""hey-nox: a wake-word home voice assistant on Grok Voice."""
import os
from pathlib import Path


def _load_env() -> None:
    """KEY=VALUE lines from ~/.config/hey-nox/env fill in unset env vars."""
    path = Path(os.environ.get("HEYNOX_CONFIG", Path.home() / ".config/hey-nox")) / "env"
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and key and not key.startswith("#") and value.strip():
            os.environ.setdefault(key.strip(), os.path.expanduser(value.strip().strip('"')))


_load_env()
