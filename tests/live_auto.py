"""Manual check against the real Twitch: picks videos, downloads, transcribes and renders."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import pipeline as P
import server as S

base = dict(S.campaigns()[0])
camp = {**base, "id": "live", "name": "Live", "sources": ["https://www.twitch.tv/irubyana"], "hashtags": []}
S.campaigns = lambda: [camp]
S.update_campaign = lambda cid, **f: camp.update(f)
S.AUTO_MIN_FREE = 0
S.DB.update(jobs=[], clips=[], auto_used={})
print("::notice::queued", S.auto_clip("live", 2, {"clips_per_video": 100, "min_len": 10, "max_len": 12, "layout": "auto"}))
for j in list(S.DB["jobs"]):
    j["status"] = "running"
    S.process(j)
    print("::notice::", j["url"], "|", j["message"])
for c in S.DB["clips"]:
    print("::notice::clip", P.probe(S.clip_path(c)), c["layout"])
assert S.DB["clips"]
