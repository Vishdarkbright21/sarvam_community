import os
from pathlib import Path

ENV_PATH = Path(__file__).resolve().parent / ".env"


def load_env(env_path: Path = ENV_PATH) -> None:
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def get_api_key() -> str:
    load_env()
    key = os.environ.get("SARVAM_API_KEY", "").strip()
    if not key:
        raise RuntimeError("SARVAM_API_KEY is missing. Add it to .env and restart the server.")
    return key


def has_api_key() -> bool:
    load_env()
    return bool(os.environ.get("SARVAM_API_KEY", "").strip())
