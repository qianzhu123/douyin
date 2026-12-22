# sc=10000 = rate-limit/transient. Harvest with retry-on-10000 (pause 10s,
# retry up to 3x per page), resume from last cursor. Target: full 695.
import re
import ast
import json
import ssl
import time
import urllib.request

s = open(r"D:\code\android\androidre\douyin\logs\e177d_followlists.log",
         encoding="utf-8", errors="replace").read()
url_following = next(u for u in re.findall(r"'url': '([^']+)'", s)
                     if "/following/" in u)
m = re.search(r"'headers': (\{[^}]+\})", s)
HDRS = {k: v for k, v in ast.literal_eval(m.group(1)).items()
        if isinstance(v, str) and v.strip()}
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE


def fetch_t(mt, off):
    u = re.sub(r"max_time=\d+", f"max_time={mt}", url_following)
    u = re.sub(r"offset=\d+", f"offset={off}", u)
    req = urllib.request.Request(u, headers=HDRS)
    with urllib.request.urlopen(req, timeout=15, context=CTX) as resp:
        return json.loads(resp.read())


out = {}
# resume: load existing 510 and find their max min_time? Simpler: restart
# from 0 but dedupe merges with previous (510 known).
max_time, offset = 0, 0
empty_streak = 0
err_streak = 0
for page in range(300):
    d = None
    for attempt in range(3):
        try:
            d = fetch_t(max_time, offset)
            if d.get("status_code") == 10000:
                print(f"p{page}: sc=10000 attempt {attempt+1}, pause 10s",
                      flush=True)
                time.sleep(10)
                continue
            break
        except Exception as e:
            print(f"p{page}: EXC {str(e)[:50]}, pause 10s", flush=True)
            time.sleep(10)
    if d is None or d.get("status_code") not in (0, None):
        err_streak += 1
        print(f"p{page}: giving up after retries (err_streak={err_streak})",
              flush=True)
        if err_streak >= 2:
            break
        continue
    err_streak = 0
    items = d.get("followings") or []
    new = 0
    for uu in items:
        sec = uu.get("sec_uid") or ""
        if sec and sec not in out:
            out[sec] = uu
            new += 1
    hm = d.get("has_more")
    mt = d.get("min_time")
    if page % 5 == 0:
        print(f"p{page}: n={len(items)} new={new} total={len(out)} hm={hm}",
              flush=True)
    if new == 0 and not items:
        empty_streak += 1
        if empty_streak >= 3:
            print("3 empty pages - stop", flush=True)
            break
        continue
    empty_streak = 0
    if not hm:
        print("has_more=False - complete", flush=True)
        break
    if mt:
        max_time = mt
    offset += len(items)
    time.sleep(1.0)

print("following total:", len(out))
json.dump(list(out.values()), open("tmp/following_full.json", "w",
                                   encoding="utf-8"), ensure_ascii=False)
