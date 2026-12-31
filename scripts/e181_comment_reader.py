# e181_comment_reader.py - read my published comments via uiautomator DOM
# on the device (protocol paths are all blocked: app gateway needs device
# signature, web has no such page, java interceptor doesn't see the
# transport). UI-based, requires device + screen each run.
#
# Flow: launch douyin -> message tab -> interaction entry -> sent-comments
# row -> uiautomator dump -> parse comments -> scroll -> repeat.
#
# Output: JSON list [{raw: "nickname | text | date"}] to argv[1].
import json
import subprocess
import sys
import time

ADB = "adb -s 192.168.43.35:5555"


def sh(cmd, timeout=30):
    return subprocess.run(cmd, shell=True, capture_output=True,
                          timeout=timeout).stdout.decode("utf-8", "replace")


def dump_ui():
    sh(f"{ADB} shell uiautomator dump /data/local/tmp/e181.xml")
    return sh(f"{ADB} shell cat /data/local/tmp/e181.xml")


def parse_comments(xml, my_nick="千逐"):
    """Extract comment rows from the IntegratedInteraction sent-comments
    list. Rows appear as text nodes: my nickname, then the comment text,
    then a date string. Parse linearly grouping between nickname markers."""
    import re
    out = []
    items = re.findall(r'text="([^"]{1,200})"', xml)
    i = 0
    while i < len(items):
        if items[i].strip() == my_nick:
            buf = []
            j = i + 1
            while j < len(items) and items[j].strip() != my_nick:
                buf.append(items[j])
                j += 1
            if buf:
                out.append({"raw": " | ".join(b[:60] for b in buf[:4])})
            i = j
        else:
            i += 1
    return out


def main():
    out_path = sys.argv[1] if len(sys.argv) > 1 else "my_comments.json"
    max_scrolls = int(sys.argv[2]) if len(sys.argv) > 2 else 10

    sh(f"{ADB} shell monkey -p com.ss.android.ugc.aweme "
       f"-c android.intent.category.LAUNCHER 1")
    time.sleep(8)
    sh(f"{ADB} shell input tap 1008 2627")  # message tab
    time.sleep(4)
    sh(f"{ADB} shell input tap 720 766")  # interaction entry
    time.sleep(5)
    sh(f"{ADB} shell input tap 720 1044")  # sent-comments row
    time.sleep(6)

    all_comments = []
    seen = set()
    for n in range(max_scrolls):
        xml = dump_ui()
        rows = parse_comments(xml)
        new = 0
        for r in rows:
            key = r["raw"][:80]
            if key not in seen:
                seen.add(key)
                all_comments.append(r)
                new += 1
        print(f"scroll {n}: +{new} (total {len(all_comments)})")
        if new == 0 and n > 0:
            break
        sh(f"{ADB} shell input swipe 720 2000 720 1000 300")
        time.sleep(3)

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(all_comments, f, ensure_ascii=False, indent=1)
    print("saved:", out_path, "total:", len(all_comments))


if __name__ == "__main__":
    main()
