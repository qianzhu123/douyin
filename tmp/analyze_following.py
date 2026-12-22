# Analyze why the following protocol harvest stopped at 300.
import json

items = json.load(open(r"D:\code\myweb\douyin\tmp\following_full.json",
                       encoding="utf-8"))
print("following harvested:", len(items))
secs = [u.get("sec_uid") for u in items]
print("unique secs:", len(set(secs)))
# dup ratio: server may return overlapping pages with cursor max_time
# (non-strict cursor can loop). If many dups, the cursor chain drifted.
