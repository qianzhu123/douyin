# tmp seed script retained as tool: backfill id_alias_cache from
# data/following_full.json (douyin_id -> sec_uid + uid + nick). Run after
# any full following harvest to make known douyin_ids queryable offline.
import json
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "data"
fl = json.loads((DATA / "following_full.json").read_text(encoding="utf-8"))
ac_path = DATA / "id_alias_cache.json"
ac = json.loads(ac_path.read_text(encoding="utf-8"))
added = 0
for u in fl:
    sec = u.get("sec_uid", "")
    uniq = u.get("unique_id", "")
    if not sec or not uniq or uniq in ac:
        continue
    ac[uniq] = {"sec_uid": sec, "uid": u.get("uid", ""),
                "nickname": u.get("nickname", ""), "ts": 0}
    added += 1
ac_path.write_text(json.dumps(ac, ensure_ascii=False, indent=1),
                   encoding="utf-8")
print(f"seeded {added}, total {len(ac)}")
