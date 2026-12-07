"""간단한 .env 로더 (KEY=VALUE 줄만 읽는다). 이미 설정된 환경변수는 덮어쓰지 않는다."""

import os
from pathlib import Path


def load_env(path: str | Path) -> None:
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
