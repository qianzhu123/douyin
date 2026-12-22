# Debug: replay with the EXACT captured URL (byte-identical) to isolate
# whether param rebuild broke the signature, vs header staleness.
import re
import ast
import json
import ssl
import urllib.request

s = open(r"D:\code\android\androidre\douyin\logs\e177d_followlists.log",
         encoding="utf-8", errors="replace").read()
m = re.search(r"'url': '([^']+)', 'headers': (\{[^}]+\})", s)
url0 = m.group(1)
raw = ast.literal_eval(m.group(2))
HDRS = {k: v for k, v in raw.items() if isinstance(v, str) and v.strip()}

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE


def go(u):
    req = urllib.request.Request(u, headers=HDRS)
    try:
        with urllib.request.urlopen(req, timeout=15, context=CTX) as resp:
            body = resp.read()
            d = json.loads(body) if body else {}
            return (resp.status, len(body), d.get("status_code"),
                    len(d.get("followings") or d.get("followers") or []))
    except Exception as e:
        return ("EXC", str(e)[:80])


print("exact url replay:", go(url0))
# tweak only count param
u2 = url0.replace("count=20", "count=30")
print("count=30:", go(u2))
