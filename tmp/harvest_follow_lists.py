# Full harvest v2: use the captured URL as a TEMPLATE - only substitute
# max_time/offset values in place (byte-preserving otherwise). Paginate
# with the max_time cursor. Both lists. Store data/follow_lists.json.
import re
import ast
import json
import ssl
import time
import urllib.request

s = open(r"D:\code\android\androidre\douyin\logs\e177d_followlists.log",
         encoding="utf-8", errors="replace").read()
captured = re.findall(r"'url': '([^']+)'", s)
url_following = next(u for u in captured if "/following/" in u)
url_follower = next(u for u in captured if "/follower/" in u)
m = re.search(r"'headers': (\{[^}]+\})", s)
raw = ast.literal_eval(m.group(1))
HDRS = {k: v for k, v in raw.items() if isinstance(v, str) and v.strip()}

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE


def fetch_templated(template, max_time, offset):
    u = re.sub(r"max_time=\d+", f"max_time={max_time}", template)
    u = re.sub(r"offset=\d+", f"offset={offset}", u)
    req = urllib.request.Request(u, headers=HDRS)
    with urllib.request.urlopen(req, timeout=15, context=CTX) as resp:
        return json.loads(resp.read())


def harvest(template, max_pages=200):
    out = {}
    max_time, offset = 0, 0
    kind = "following" if "/following/" in template else "follower"
    for page in range(max_pages):
        try:
            d = fetch_templated(template, max_time, offset)
        except Exception as e:
            print(f"  {kind} p{page}: EXC {str(e)[:60]}", flush=True)
            break
        if d.get("status_code") != 0:
            print(f"  {kind} p{page}: sc={d.get('status_code')} stop", flush=True)
            break
        items = d.get("followings") or d.get("followers") or []
        new = 0
        for u in items:
            sec = u.get("sec_uid") or ""
            if sec and sec not in out:
                out[sec] = {
                    "uid": str(u.get("uid") or ""),
                    "sec_uid": sec,
                    "nickname": u.get("nickname") or "",
                    "unique_id": u.get("unique_id") or "",
                }
                new += 1
        has_more = d.get("has_more")
        mt = d.get("min_time")
        print(f"  {kind} p{page}: items={len(items)} new={new} "
              f"total={len(out)} has_more={has_more}", flush=True)
        if not items or not has_more or new == 0:
            break
        if mt:
            max_time = mt
        offset += len(items)
        time.sleep(1.0)
    return out


print("=== following ===", flush=True)
following = harvest(url_following)
print(f"following: {len(following)}", flush=True)
print("=== follower ===", flush=True)
follower = harvest(url_follower)
print(f"follower: {len(follower)}", flush=True)

sec_f = set(follower)
one_way = [u for u in following.values() if u["sec_uid"] not in sec_f]
print(f"one-way: {len(one_way)}", flush=True)

json.dump({"following": list(following.values()),
           "follower": list(follower.values()),
           "one_way": one_way,
           "harvested_at": time.time()},
          open(r"D:\code\myweb\douyin\data\follow_lists.json", "w",
               encoding="utf-8"), ensure_ascii=False, indent=1)
print("saved data/follow_lists.json", flush=True)
