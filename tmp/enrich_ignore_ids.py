# tmp tool: enrich oneway_ignore.json entries missing douyin_id via the
# zero-device legacy resolver (sec_uid -> unique_id). Persist results.
import json
import sys
import time
from pathlib import Path

ROOT = Path(r"D:\code\myweb\douyin")
DATA = ROOT / "data"
IG = DATA / "oneway_ignore.json"

sys.path.insert(0, str(ROOT))
from backend.user_query import _legacy_resolve  # sec_uid -> card

ig = json.loads(IG.read_text(encoding="utf-8"))
fixed = 0
for sec, v in ig.items():
    if v.get("douyin_id"):
        continue
    r = _legacy_resolve(sec)
    if r and r.get("unique_id"):
        v["douyin_id"] = r["unique_id"]
        if r.get("nickname") and not v.get("nick"):
            v["nick"] = r["nickname"]
        fixed += 1
        print(f"  {v.get('nick') or sec[:20]} -> {r['unique_id']}")
    else:
        print(f"  {v.get('nick') or sec[:20]} -> NO DATA (true hidden?)")
    time.sleep(0.3)

IG.write_text(json.dumps(ig, ensure_ascii=False, indent=1), encoding="utf-8")
print(f"enriched {fixed}")
