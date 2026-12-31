# e182_comment_manager.py - detect + delete my published comments via
# device UI automation (verified 2026-12-31 live: detect 43 comments,
# delete cycle confirmed end-to-end).
#
# IMPORTANT: requires device authorization (device-debug flag) and the
# device screen ON. All protocol paths for own-comment list/delete are
# signature-gated (verified 12-30/31), so UI automation is the only route.
#
# Usage:
#   python e182_comment_manager.py detect [max_scrolls]   -> my_comments.json
#   python e182_comment_manager.py delete <text-substr>   -> deletes the
#       first comment containing <text-substr> (long-press then confirm)
#
# Wrap-up (screen off) is the caller's duty.
import json
import re
import subprocess
import sys
import time

ADB = ["adb", "-s", "192.168.43.35:5555"]
MY_NICK = "\u5343\u9010"  # qian zhu


def sh(cmd, timeout=30):
    return subprocess.run(cmd, shell=True, capture_output=True,
                          timeout=timeout).stdout.decode("utf-8", "replace")


def dump():
    sh(" ".join(ADB) + " shell uiautomator dump /data/local/tmp/e182.xml")
    return sh(" ".join(ADB) + " shell cat /data/local/tmp/e182.xml")


def texts_of(xml):
    return [x for x in re.findall(r'text="([^"]{1,200})"', xml) if x.strip()]


def navigate_to_sent_comments():
    """Launch app -> message tab -> interaction entry -> title button ->
    sent-comments row. Waits between steps."""
    sh(" ".join(ADB) + " shell monkey -p com.ss.android.ugc.aweme "
       "-c android.intent.category.LAUNCHER 1")
    time.sleep(8)
    sh(" ".join(ADB) + " shell input tap 1008 2627")  # message tab
    time.sleep(4)
    sh(" ".join(ADB) + " shell input tap 720 766")  # interaction entry
    time.sleep(5)
    xml = dump()
    # popup with received/sent rows may auto-open; if not, tap the title
    if "fasong" not in xml and "\u53d1\u51fa\u7684\u8bc4\u8bba" not in xml:
        sh(" ".join(ADB) + " shell input tap 366 176")  # title button
        time.sleep(4)
        xml = dump()
    m = re.search(
        r'text="[^"]*sent-comments-marker[^"]*"',
        xml)  # placeholder, replaced below
    # find the sent-comments row by its text
    m = re.search(
        r'text="\u53d1\u51fa\u7684\u8bc4\u8bba"[^>]*bounds='
        r'"\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', xml)
    if m:
        x = (int(m.group(1)) + int(m.group(3))) // 2
        y = (int(m.group(2)) + int(m.group(4))) // 2
        sh(" ".join(ADB) + f" shell input tap {x} {y}")
        time.sleep(6)
    return dump()


def parse_comments(xml):
    items = texts_of(xml)
    out, i = [], 0
    while i < len(items):
        if items[i].strip() == MY_NICK:
            buf, j = [], i + 1
            while j < len(items) and items[j].strip() != MY_NICK:
                buf.append(items[j])
                j += 1
            if buf:
                out.append(" | ".join(b[:60] for b in buf[:3]))
            i = j
        else:
            i += 1
    return out


def detect(max_scrolls=10):
    xml = navigate_to_sent_comments()
    all_c, seen = [], set()
    for n in range(max_scrolls):
        rows = parse_comments(xml)
        new = 0
        for c in rows:
            if c[:60] not in seen:
                seen.add(c[:60])
                all_c.append(c)
                new += 1
        print(f"scroll {n}: +{new} (total {len(all_c)})")
        if new == 0 and n > 0:
            break
        sh(" ".join(ADB) + " shell input swipe 720 2000 720 1000 300")
        time.sleep(3)
        xml = dump()
    with open("my_comments.json", "w", encoding="utf-8") as f:
        json.dump(all_c, f, ensure_ascii=False, indent=1)
    print("saved my_comments.json, total:", len(all_c))
    return all_c


def delete(text_substr):
    xml = navigate_to_sent_comments()
    for n in range(12):
        items = texts_of(xml)
        idx = [i for i, x in enumerate(items) if text_substr in x]
        if idx:
            m = re.search(
                r'text="[^"]*' + re.escape(text_substr) +
                r'[^"]*"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', xml)
            if m:
                y = (int(m.group(2)) + int(m.group(4))) // 2
                print(f"found at y={y}, long-pressing...")
                sh(" ".join(ADB) + f" shell input swipe 720 {y} 720 {y} 1200")
                time.sleep(3)
                xml2 = dump()
                m2 = re.search(
                    r'text="\u5220\u9664\u8bc4\u8bba"[^>]*bounds='
                    r'"\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', xml2)
                if m2:
                    x = (int(m2.group(1)) + int(m2.group(3))) // 2
                    y2 = (int(m2.group(2)) + int(m2.group(4))) // 2
                    sh(" ".join(ADB) + f" shell input tap {x} {y2}")
                    time.sleep(3)
                    print("deleted.")
                    return True
        sh(" ".join(ADB) + " shell input swipe 720 2000 720 1000 300")
        time.sleep(3)
        xml = dump()
    print("comment not found:", text_substr)
    return False


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "detect"
    if cmd == "detect":
        detect(int(sys.argv[2]) if len(sys.argv) > 2 else 10)
    elif cmd == "delete":
        if len(sys.argv) < 3:
            print("usage: delete <text-substr>")
            sys.exit(1)
        delete(sys.argv[2])
    else:
        print("usage: detect [max_scrolls] | delete <text-substr>")
