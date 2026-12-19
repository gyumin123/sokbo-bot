"""간단한 .env 로더 (KEY=VALUE 줄만 읽는다). 이미 설정된 환경변수는 덮어쓰지 않는다."""

import os
from pathlib import Path


def replace_chat_id(path: str | Path, old: str, new: str) -> bool:
    """.env의 TELEGRAM_CHAT_ID에서 old만 new로 바꾼다. 다른 줄과 파일 권한은 그대로 둔다. 바꿨으면 True."""
    p = Path(path)
    if not p.exists():
        return False
    lines, changed = p.read_text(encoding="utf-8").split("\n"), False
    for i, line in enumerate(lines):
        key, eq, value = line.partition("=")
        if key.strip() != "TELEGRAM_CHAT_ID" or not eq:
            continue
        ids = [x.strip() for x in value.strip().strip("\"'").split(",") if x.strip()]
        if old in ids:
            lines[i] = f"{key}=" + ",".join(dict.fromkeys(new if x == old else x for x in ids))
            changed = True
    if changed:  # 토큰이 든 파일이라, 쓰다 끊겨도 깨지지 않게 임시 파일에 쓰고 바꿔치기한다
        tmp = p.with_name(p.name + ".tmp")
        tmp.unlink(missing_ok=True)
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        os.chmod(tmp, p.stat().st_mode & 0o777)
        tmp.replace(p)
    return changed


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
