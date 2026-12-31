import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import pipeline as P  # noqa: E402
import server as S  # noqa: E402

CID = "auto-test"
PAGE = "https://www.twitch.tv/irubyana/clips?range=all"


def listing(url, limit, settings):
    return [{"url": f"https://www.twitch.tv/irubyana/clip/Clip{i}", "title": f"Clip {i}", "duration": 30} for i in range(40)][:limit]


class Links(unittest.TestCase):
    def test_channel_pages(self):
        for u in ("https://www.twitch.tv/irubyana", "https://twitch.tv/irubyana/", PAGE, "https://www.twitch.tv/irubyana/clips"):
            self.assertEqual(P.channel_page(u), PAGE)
        self.assertIn("range=7d", P.channel_page("https://www.twitch.tv/irubyana/clips?range=7d"))
        self.assertTrue(P.channel_page("https://www.youtube.com/@abc"))
        self.assertTrue(P.channel_page("https://www.youtube.com/@abc/videos"))
        self.assertTrue(P.channel_page("https://kick.com/tjr"))

    def test_single_videos_are_not_channels(self):
        for u in ("https://www.twitch.tv/videos/123456", "https://www.twitch.tv/irubyana/clip/Abc-1", "https://clips.twitch.tv/Abc-1",
                  "https://www.youtube.com/watch?v=abcdefghijk&list=PL1", "https://youtu.be/abcdefghijk", "https://www.youtube.com/shorts/abcdefghijk",
                  "https://kick.com/tjr/videos/uuid", r"C:\Users\a\b.mp4", "/tmp/a.mp4", "https://drive.google.com/drive/folders/x"):
            self.assertIsNone(P.channel_page(u), u)

    def test_same_video_same_key(self):
        self.assertEqual(P.video_key("https://clips.twitch.tv/Abc-1"), P.video_key("https://www.twitch.tv/x/clip/Abc-1?t=1"))
        self.assertEqual(P.video_key("https://youtu.be/abcdefghijk"), P.video_key("https://www.youtube.com/watch?v=abcdefghijk"))


class Auto(unittest.TestCase):
    def setUp(self):
        base = dict(S.campaigns()[0])
        self.camps = [{**base, "id": CID, "name": "Auto Test", "sources": [PAGE]}]
        for k, v in {"jobs": [], "clips": [], "auto_used": {}, "auto_keep": {}}.items():
            S.DB[k] = v
        S.QUEUE.clear(); S.AUTO_NOTE.clear(); S.AUTO_NEXT.clear()
        for p in (mock.patch.object(S, "campaigns", lambda: self.camps), mock.patch.object(P, "list_source", listing),
                  mock.patch.object(S, "update_campaign", lambda cid, **f: self.camps[0].update(f)), mock.patch.object(S, "AUTO_MIN_FREE", 0),
                  mock.patch.object(S, "save_db", lambda: None)):  # never touch real saved data
            p.start(); self.addCleanup(p.stop)

    def urls(self):
        return [j["url"].rsplit("/", 1)[-1] for j in S.DB["jobs"]]

    def test_never_repeats_even_after_jobs_are_removed(self):
        S.auto_clip(CID, 3)
        S.DB["jobs"] = []
        S.auto_clip(CID, 3)
        self.assertEqual(self.urls(), ["Clip3", "Clip4", "Clip5"])

    def test_goes_past_the_first_page_then_runs_out(self):
        self.assertEqual(S.auto_clip(CID, 38), 38)
        self.assertEqual(S.auto_clip(CID, 5), 2)
        self.assertEqual(S.auto_clip(CID, 5), 0)

    def test_your_amounts_are_used_as_set(self):
        r = S.APP.test_client().post(f"/api/auto/{CID}", json={"count": 25, "settings": {"videos": 25, "clips_per_video": 100}})
        self.assertEqual(r.get_json()["queued"], 25)
        self.assertEqual(S.DB["jobs"][0]["settings"]["clips_per_video"], 100)

    def test_uses_a_channel_pasted_before(self):
        self.camps[0]["sources"] = []
        S.DB["jobs"] = [{"id": "a", "url": PAGE, "campaign": CID, "status": "error"}]
        self.assertEqual(S.auto_clip(CID, 2), 2)

    def test_drive_footage_first_and_once(self):
        self.camps[0]["sources"] = ["https://drive.google.com/drive/folders/abc", PAGE]
        S.auto_clip(CID, 3)
        self.assertEqual(len(S.DB["jobs"]), 1)
        S.auto_clip(CID, 3)
        self.assertEqual(self.urls()[1:], ["Clip0", "Clip1", "Clip2"])

    def test_campaigns_take_turns(self):
        S.LAST_TURN.clear()
        S.DB["jobs"] = [{"id": f"{c}{i}", "campaign": c, "status": "queued", "url": "u"} for c, n in (("a", 4), ("b", 2)) for i in range(n)]
        S.QUEUE.extend(j["id"] for j in S.DB["jobs"])
        got = []
        while S.QUEUE:
            got.append(S.next_job()); time.sleep(0.002)
        self.assertEqual(got, ["a0", "b0", "a1", "b1", "a2", "a3"])

    def test_each_campaign_keeps_its_own_amounts(self):
        S.DB["camp_amounts"] = {}
        before = dict(S.DB["settings"])
        c = S.APP.test_client()
        c.post("/api/settings", json={"campaign": CID, "settings": {"videos": 100, "min_len": 10, "max_len": 12}})
        self.assertEqual((S.amounts_for(CID)["videos"], S.amounts_for(CID)["max_len"]), (100, 12))
        self.assertEqual((S.amounts_for("other")["videos"], S.amounts_for("other")["max_len"]), (5, 45))
        self.assertEqual(S.DB["settings"], before)

    def test_long_list_never_hides_another_campaign(self):
        S.DB["jobs"] = [{"id": "x", "campaign": "b", "status": "running"}] + [{"id": str(i), "campaign": "a", "status": "queued"} for i in range(100)]
        shown, left = S.jobs_to_show()
        self.assertEqual(shown[0]["id"], "x")
        self.assertEqual(left["a"]["waiting"], 100)

    def test_no_channel_is_explained(self):
        self.camps[0]["sources"] = []
        r = S.APP.test_client().post(f"/api/auto/{CID}", json={"count": 3})
        self.assertEqual(r.status_code, 400)
        self.assertIn("no channel", r.get_json()["error"])

    def test_pasting_a_channel_page_queues_its_videos(self):
        self.camps[0]["sources"] = []
        j = {"id": "p", "url": "https://www.twitch.tv/irubyana", "campaign": CID, "status": "running", "settings": {"videos": 12}}
        S.DB["jobs"] = [j]
        S.process(j)
        self.assertEqual(len(S.DB["jobs"]), 13)
        self.assertEqual(self.camps[0]["sources"], [PAGE])

    def test_keep_going(self):
        c = S.APP.test_client()
        c.post(f"/api/auto/{CID}/keep", json={"on": True})
        S.auto_tick(); S.auto_tick()
        self.assertEqual(len(S.DB["jobs"]), 2)  # waits for those to finish
        for j in S.DB["jobs"]:
            j.update(status="error", finished=time.time())
        S.AUTO_NEXT.clear(); S.auto_tick()
        self.assertEqual(len(S.DB["jobs"]), 2)  # both failed: pauses
        for j in S.DB["jobs"]:
            j["status"] = "done"
        S.auto_tick()
        self.assertEqual(len(S.DB["jobs"]), 4)
        c.post(f"/api/auto/{CID}/keep", json={"on": False})
        for j in S.DB["jobs"]:
            j["status"] = "done"
        S.AUTO_NEXT.clear(); S.auto_tick()
        self.assertEqual(len(S.DB["jobs"]), 4)

    def test_keep_going_stops_at_ten_ready(self):
        S.DB["auto_keep"] = {CID: True}
        S.DB["clips"] = [{"id": str(i), "campaign": CID, "status": "ready", "file": "x/y.mp4"} for i in range(10)]
        with mock.patch.object(S, "clip_path", lambda c: Path(__file__)):
            S.auto_tick()
        self.assertEqual(S.DB["jobs"], [])


class Render(unittest.TestCase):
    CMD = ["ffmpeg", "-y", "-ss", "0", "-i", "a", "out.mp4"]

    def test_second_try_uses_less_memory(self):
        calls = []

        def fake(cmd, cwd=None):
            calls.append(cmd)
            if len(calls) == 1:
                raise RuntimeError("ffmpeg failed: stopped")
        with mock.patch.object(P, "run", fake):
            P.run_render(self.CMD, Path("."))
        self.assertEqual(calls[1][-3:], ["-threads", "2", "out.mp4"])

    def test_reason_is_readable(self):
        m = P.ffmpeg_problem(3221225477, "Stream mapping:\nPress [q] to stop, [?] for help")
        self.assertIn("0xc0000005", m)
        self.assertNotIn("Press [q]", m)


if __name__ == "__main__":
    unittest.main()
