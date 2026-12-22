# Replay with urllib (avoids httpx header encoding pitfalls) and dump the
# exact failing header.
import re
import ast
import json
import ssl
import urllib.request

s = open(r"D:\code\android\androidre\douyin\logs\e177d_followlists.log",
         encoding="utf-8", errors="replace").read()
m = re.search(r"'url': '([^']+)', 'headers': (\{[^}]+\})", s)
url = m.group(1)
raw = ast.literal_eval(m.group(2))
hdrs = {}
for k, v in raw.items():
    if isinstance(v, str) and v.strip():
        hdrs[k] = v

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

UA = hdrs.get("User-Agent") or hdrs.get("user-agent") or (
    "com.ss.android.ugc.aweme/400701 (Linux; U; Android 11; zh_CN; "
    "Pixel 2 XL; Build/RP1A.201005.004.A1)")
req_headers = {**hdrs, "User-Agent": UA}
req = urllib.request.Request(url, headers=req_headers)
try:
    with urllib.request.urlopen(req, timeout=15, context=CTX) as resp:
        body = resp.read()
        print("replay:", resp.status, "| len:", len(body))
        if body:
            d = json.loads(body)
            print("sc:", d.get("status_code"),
                  "| followings:", len(d.get("followings") or []),
                  "| total:", d.get("total"), "| min_time:", d.get("min_time"))
except Exception as e:
    print("EXC:", str(e)[:200])
