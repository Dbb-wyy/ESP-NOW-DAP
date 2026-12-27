"""Create local ESP-NOW pairing material shared by role builds."""
from pathlib import Path
import os
import secrets

path = Path(__file__).resolve().parents[1] / ".local" / "wlink_pair.h"
path.parent.mkdir(mode=0o700, exist_ok=True)
if not path.exists():
    key = ", ".join(f"0x{x:02x}" for x in secrets.token_bytes(16))
    group = secrets.randbelow(0xffffffff) + 1
    with open(path, "x", opener=lambda name, flags: os.open(name, flags, 0o600)) as out:
        out.write(f"#define LINK_GROUP {group}u\n")
        out.write(f"static const uint8_t link_lmk[16] = {{{key}}};\n")
