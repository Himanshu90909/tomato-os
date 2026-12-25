"""Create a fresh API key for every seeded team and write them to .secrets/keys.json (gitignored)."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "packages" / "shared"))

from tomato import db, redisx  # noqa: E402
from tomato.security import new_api_key  # noqa: E402


async def main() -> None:
    await db.init_pool(min_size=1, max_size=3)
    teams = await db.fetch("SELECT id, slug FROM teams ORDER BY slug")
    out = {}
    for t in teams:
        await db.execute("UPDATE api_keys SET revoked_at=now() WHERE team_id=$1 AND revoked_at IS NULL", t["id"])
        raw, prefix, kh = new_api_key(t["slug"])
        await db.execute(
            "INSERT INTO api_keys (team_id, key_hash, prefix, label) VALUES ($1,$2,$3,'rotated')",
            t["id"], kh, prefix)
        out[t["slug"]] = raw
    await redisx.bump_auth_epoch()
    (ROOT / ".secrets").mkdir(exist_ok=True)
    (ROOT / ".secrets" / "keys.json").write_text(json.dumps(out, indent=2))
    print(json.dumps({k: v[:18] + "..." for k, v in out.items()}, indent=2))
    await db.close_pool()
    await redisx.close()


if __name__ == "__main__":
    asyncio.run(main())
