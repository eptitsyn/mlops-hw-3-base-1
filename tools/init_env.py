"""Generate per-clone credentials without overwriting an existing environment."""

import os
import secrets
from pathlib import Path

root = Path(__file__).resolve().parents[1]
template = (root / ".env.example").read_text().splitlines()
with os.fdopen(
    os.open(root / ".env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
) as out:
    for line in template:
        key = line.partition("=")[0]
        if key.startswith("TOKEN_") or key.endswith(("PASSWORD", "SECRET")):
            line = f"{key}={secrets.token_hex(24)}"
        print(line, file=out)
