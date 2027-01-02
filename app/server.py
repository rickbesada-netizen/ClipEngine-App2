"""Clip Engine local server. Run START.bat (Windows) or `python app/server.py`."""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

if getattr(_sys, "frozen", False) and (_sys.stdout is None or _sys.stderr is None):
    # Windowed ClipEngine.exe has no console: send output to a log file next to the data
    _log_dir = _Path(_sys.executable).resolve().parent / "ClipEngine data"
    _log_dir.mkdir(parents=True, exist_ok=True)
    _log = open(_log_dir / "clip-engine.log", "a", encoding="utf-8", buffering=1)
    _sys.stdout = _sys.stderr = _log

import html
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import uuid
import webbrowser
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pipeline as P  # noqa: E402
import youtube as YT  # noqa: E402
import meta as META  # noqa: E402
import tiktok as TT  # noqa: E402
import campaign_import as CI  # noqa: E402
import brief_rules as BR  # noqa: E402
import kit as KIT  # noqa: E402
import cloudsync as CS  # noqa: E402
import finder as FIND  # noqa: E402
import app_updater  # noqa: E402

APP = Flask(__name__, static_folder=str(P.APP_DIR / "static"), static_url_path="/static")
DB_PATH = P.DATA / "db.json"
CAMPAIGNS_PATH = P.APP_DIR / "campaigns.json"
if getattr(sys, "frozen", False):
    # In the exe, keep an editable copy of the campaign presets beside the data folder.
    CAMPAIGNS_PATH = P.DATA / "campaigns.json"
    if not CAMPAIGNS_PATH.exists():
        CAMPAIGNS_PATH.write_text((P.APP_DIR / "campaigns.json").read_text(encoding="utf-8"), encoding="utf-8")
LOCK = threading.RLock()
PORT = int(os.environ.get("CLIP_ENGINE_PORT", "5050"))
RUN_PORT = PORT
try:
    from build_info import BUILD  # written by the Windows build: every build gets its own number
except Exception:  # noqa: BLE001
    BUILD = "dev"
APP_VERSION = f"1.9.{BUILD}"  # must change every release: a new exe only replaces a running copy with a different version
UPDATE_SERVICE = app_updater.UpdateService(BUILD)


DEFAULT_SETTINGS = {
    "auto_update": True,
    "videos": 5, "clips_per_video": 4, "min_len": 20, "max_len": 45, "layout": "auto", "captions": True,
    "hook_overlay": True, "whisper_model": "base", "max_height": 1080, "cookies_browser": "none",
    "cookies_file": "", "use_ollama": False, "youtube_privacy": "public", "ollama_model": "", "caption_style": {"upper": True, "size": 96},
    "clean_language": True, "mute_swears": True, "avoid_swearing": True, "clips_folder": "", "trickster_port": 53200, "trickster_token": "", "finder_platforms": [], "finder_min_rate": 0, "finder_min_budget": 300, "finder_hide_apply": False, "finder_pool": True,
}


def load_db() -> dict:
    for cand in (DB_PATH, DB_PATH.with_suffix(".tmp")):
        if cand.exists():
            try:
                d = json.loads(cand.read_text(encoding="utf-8"))
                if isinstance(d, dict):
                    d.setdefault("clips", []); d.setdefault("jobs", [])
                    return d
            except Exception:  # noqa: BLE001
                traceback.print_exc()
                # never overwrite a save file we couldn't read: keep a copy
                try:
                    cand.replace(cand.with_name(f"db-unreadable-{int(time.time())}.json"))
                except OSError:
                    pass
    return {"jobs": [], "clips": [], "settings": dict(DEFAULT_SETTINGS), "campaign": None}


DB = load_db()
DB.setdefault("settings", {})
for k, v in DEFAULT_SETTINGS.items():
    DB["settings"].setdefault(k, v)
RESUME_AT_START: list = []  # jobs Clip Engine was in the middle of when it closed: they carry on by themselves
for j in DB["jobs"]:
    if j["status"] in ("queued", "running", "cancelling"):
        if j["status"] == "cancelling":
            j["status"], j["message"] = "stopped", "Stopped."
        else:
            j["status"], j["message"], j["progress"] = "queued", "Carrying on after Clip Engine restarted", 0
            RESUME_AT_START.append(j["id"])
    elif (j["status"] == "error" and (j.get("interrupted") or "stopped suddenly without giving a reason (code 0x1)" in (j.get("message") or ""))
          and int(j.get("auto_resumed") or 0) < 3
          and time.time() - (j.get("finished") or 0) < 6 * 3600):
        # killed mid-clip because the app was closed or updated: try again once, automatically
        j["status"], j["message"], j["progress"] = "queued", "Carrying on after Clip Engine restarted", 0
        j["auto_resumed"] = int(j.get("auto_resumed") or 0) + 1
        RESUME_AT_START.append(j["id"])


def save_db():
    with LOCK:
        tmp = DB_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(DB, indent=1), encoding="utf-8")
        tmp.replace(DB_PATH)
    SYNC_WAKE.set()


SYNC_WAKE = threading.Event()


def write_campaigns_text(text: str, encoding: str = "utf-8"):
    tmp = CAMPAIGNS_PATH.with_suffix(".tmp")
    tmp.write_text(text, encoding=encoding)
    tmp.replace(CAMPAIGNS_PATH)
    SYNC_WAKE.set()


_CAMP_CACHE: dict = {"list": None}


def campaigns() -> list[dict]:
    """The campaign list. A read can fail for a moment on Windows while the file is being saved, so retry and
    fall back to the last good copy. Only a file that stays broken is set aside (never the presets over real data)."""
    last_err = None
    for attempt in range(5):
        try:
            lst = json.loads(CAMPAIGNS_PATH.read_text(encoding="utf-8"))
            if isinstance(lst, list) and lst:
                _CAMP_CACHE["list"] = lst
                return lst
            last_err = ValueError("empty campaign list")
        except FileNotFoundError as e:
            last_err = e
            if not CAMPAIGNS_PATH.with_suffix(".tmp").exists():
                break  # really missing (first run)
        except Exception as e:  # noqa: BLE001
            last_err = e
        time.sleep(0.05 * (attempt + 1))
    if _CAMP_CACHE["list"]:
        return _CAMP_CACHE["list"]  # a save is in progress or the disk is busy: use the last good list
    print("campaigns file problem:", last_err, flush=True)
    builtin = P.APP_DIR / "campaigns.json"
    lst = json.loads(builtin.read_text(encoding="utf-8"))
    try:
        if CAMPAIGNS_PATH != builtin:
            if CAMPAIGNS_PATH.exists():
                CAMPAIGNS_PATH.replace(CAMPAIGNS_PATH.with_name(f"campaigns-unreadable-{int(time.time())}.json"))
            CAMPAIGNS_PATH.write_text(json.dumps(lst, indent=2), encoding="utf-8")
    except OSError:
        pass
    _CAMP_CACHE["list"] = lst
    return lst


def restore_set_aside_campaigns() -> int:
    """Brings back campaigns from files an older version set aside by mistake (campaigns-unreadable-*.json).
    Restored campaigns are marked as changed so sync puts them back on every computer."""
    found = sorted(CAMPAIGNS_PATH.parent.glob("campaigns-unreadable-*.json"))
    if not found:
        return 0
    lst = campaigns()
    have = {c["id"] for c in lst}
    added = 0
    for f in found:
        try:
            old = json.loads(f.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        for c in old if isinstance(old, list) else []:
            if isinstance(c, dict) and c.get("id") and c["id"] not in have:
                c["_restored"] = int(time.time())
                lst.append(c)
                have.add(c["id"])
                added += 1
        try:
            f.replace(f.with_name(f.name.replace("unreadable", "restored")))
        except OSError:
            pass
    if added:
        write_campaigns_text(json.dumps(lst, indent=2), encoding="utf-8")
        _CAMP_CACHE["list"] = lst
        print(f"Restored {added} campaign(s) that were set aside by mistake", flush=True)
    return added


def campaign_by_id(cid: str) -> dict:
    for c in campaigns():
        if c["id"] == cid:
            return c
    return campaigns()[0]


def slug(s: str, n: int = 40) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (s or "clip").lower()).strip("-")[:n] or "clip"



# ---------------------------------------------------------------- clip files: one folder per campaign, readable names
def campaign_folder_name(camp_id: str) -> str:
    camp = next((c for c in campaigns() if c["id"] == camp_id), None)
    name = camp["name"] if camp else camp_id
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name).strip().rstrip(". ") or camp_id


def new_clip_relpath(camp_id: str, title: str, keep: str | None = None) -> str:
    folder = campaign_folder_name(camp_id)
    (P.CLIP_DIR / folder).mkdir(parents=True, exist_ok=True)
    base = re.sub(r"#\w+", "", title or "Clip")
    base = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", base).strip().rstrip(". ")[:80].strip() or "Clip"
    n, k = base, 2
    while (P.CLIP_DIR / folder / f"{n}.mp4").exists() and f"{folder}/{n}.mp4" != keep:
        n = f"{base} ({k})"; k += 1
    return f"{folder}/{n}.mp4"


def clip_path(c: dict) -> Path:
    return P.CLIP_DIR / Path(c["file"])


def thumb_path(c: dict) -> Path:
    return P.THUMB_DIR / f"{c['id']}.jpg"


def organise_clips():
    """Moves clips from older versions (all in one folder) into campaign folders with readable names."""
    changed = False
    for c in DB["clips"]:
        try:
            if "/" not in c["file"]:
                old = P.CLIP_DIR / c["file"]
                if old.exists():
                    rel = new_clip_relpath(c["campaign"], c.get("hook") or c.get("source_title") or "Clip")
                    shutil.move(str(old), str(P.CLIP_DIR / rel))
                    c["file"] = rel
                    changed = True
                oldt = P.CLIP_DIR / (c.get("thumb") or "")
                if c.get("thumb") and oldt.is_file():
                    shutil.move(str(oldt), str(thumb_path(c)))
                c["thumb"] = f"{c['id']}.jpg"
        except Exception:  # noqa: BLE001
            traceback.print_exc()
    if changed:
        save_db()



def safe_hook(hook: str, title: str, camp_name: str) -> str:
    """A hook with no swearing at all and at least 3 real words; falls back to the video title, then the campaign."""
    for cand in (hook, P.clean_text(hook or ""), P.title_hook(title or ""), f"{camp_name} best moments"):
        if cand and P.is_clean_hook(cand):
            return cand.strip()
    return f"{camp_name} best moments"


def clean_old_captions():
    """Removes swearing from captions and hooks of clips made by older versions, and queues their videos to be
    remade without it (on-screen text and audio)."""
    if not DB["settings"].get("clean_language", True):
        return
    n = 0
    with LOCK:
        for c in DB["clips"]:
            words_bad = any(P.has_swear(w["w"]) for w in c.get("words", []) if c["start"] - 0.5 <= w["s"] <= c["end"] + 0.5)
            hook_bad = P.has_swear(c.get("hook", ""))
            cap_bad = P.has_swear(c.get("caption", ""))
            if not (hook_bad or cap_bad or words_bad):
                continue
            if c.get("clean_v") == 2:
                continue  # already remade (or can't be)
            old_hook = c.get("hook", "")
            if hook_bad:
                c["hook"] = safe_hook(old_hook, c.get("source_title", ""), campaign_by_id(c["campaign"]).get("name", ""))
            cap = c.get("caption", "")
            if old_hook and cap.startswith(old_hook):
                cap = c["hook"] + cap[len(old_hook):]
            c["caption"] = P.clean_text(cap)
            c["needs_recut"] = True
            n += 1
    if n:
        save_db()
        print(f"Found {n} clip(s) with swearing; remaking them clean", flush=True)


def render_again(c: dict, start: float, end: float, hook: str, layout: str | None = None):
    """Re-renders a clip from its source video. Raises if the source is gone."""
    src = Path(c.get("source_path") or "")
    if not c.get("source_path") or not src.exists():
        raise FileNotFoundError("The source video was deleted, so this clip can't be re-cut.")
    c2 = {**c, "start": start, "end": end, "hook": hook}
    settings = {**DB["settings"], "layout": layout or DB["settings"]["layout"], **brand_settings(campaign_by_id(c["campaign"]))}
    info = {"w": c["src_w"], "h": c["src_h"]}
    tmp = P.WORK_DIR / f"rerender-{c['id']}.mp4"
    r = P.render_clip(src, info, c2, c.get("words", []), settings, tmp, thumb_path(c))
    with LOCK:
        old = clip_path(c)
        try:
            old.unlink()
        except OSError:
            pass
        new_name = new_clip_relpath(c["campaign"], hook, keep=c["file"])
        (P.CLIP_DIR / new_name).parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(tmp), str(P.CLIP_DIR / new_name))
        c.update(start=start, end=end, hook=hook, file=new_name, thumb=f"{c['id']}.jpg", **r)
    save_db()


def fix_sworn_clips():
    """Background: remakes clips flagged by clean_old_captions, one at a time, when the app is otherwise idle."""
    time.sleep(30)
    while True:
        todo = [c for c in DB["clips"] if c.get("needs_recut")]
        if not todo:
            time.sleep(60)
            continue
        if QUEUE or any(j["status"] == "running" for j in DB["jobs"]):
            time.sleep(20)  # clipping comes first
            continue
        c = todo[0]
        try:
            if not clip_path(c).exists():
                raise FileNotFoundError("video is on another computer")
            render_again(c, c["start"], c["end"], c["hook"])
            c.pop("swear_note", None)
            print("Remade clean:", c["file"], flush=True)
        except FileNotFoundError as e:
            if "another computer" not in str(e):
                c["swear_note"] = "Has swearing in the video and the source was deleted, so it can't be remade. Delete it rather than post it."
        except Exception as e:  # noqa: BLE001
            print("fix_sworn_clips:", e, flush=True)
            c["swear_note"] = "Couldn't remake this clip without the swearing. Delete it rather than post it."
        with LOCK:
            c.pop("needs_recut", None)
            c["clean_v"] = 2
        save_db()


def recover_clips():
    """Adds clip videos found in the clips folders that the save file doesn't know about (e.g. after a lost save)."""
    known = {str(Path(c["file"])).lower() for c in DB["clips"]}
    by_name = {campaign_folder_name(c["id"]).lower(): c["id"] for c in campaigns()}
    added = 0
    for f in sorted(P.CLIP_DIR.rglob("*.mp4")):
        rel = f.relative_to(P.CLIP_DIR)
        if "YouTube uploads" in rel.parts or "Campaign assets" in rel.parts or str(rel).lower() in known:
            continue
        top = rel.parts[0].lower() if len(rel.parts) > 1 else ""
        camp = by_name.get(top)
        if not camp:
            low = f.stem.lower()
            camp = next((cid for cid in by_name.values() if low.startswith(cid + "-")), None) or campaigns()[0]["id"]
        cid = uuid.uuid4().hex[:8]
        hook = re.sub(r"-[0-9a-f]{6,8}$", "", f.stem)
        hook = re.sub(r"[-_]+", " ", hook).strip() if "/" not in str(rel).replace("\\", "/") else f.stem
        c = {"id": cid, "job": None, "campaign": camp, "file": str(rel).replace("\\", "/"), "thumb": f"{cid}.jpg",
             "source_title": "(recovered clip)", "source_url": "", "source_path": "", "start": 0.0, "end": P.probe(f)["duration"] or 0.0,
             "score": 0, "reasons": ["recovered from your clips folder"], "text": "", "hook": hook,
             "caption": P.caption_text(hook, campaign_by_id(camp)), "status": "ready", "posts": [], "created": f.stat().st_mtime,
             "layout": "native", "src_w": 1080, "src_h": 1920}
        try:
            subprocess.run([P.FFMPEG, "-y", "-ss", "1.0", "-i", str(f), "-frames:v", "1", "-vf", "scale=360:-2", str(thumb_path(c))],
                           capture_output=True, creationflags=P._NO_WINDOW, timeout=60)
        except Exception:  # noqa: BLE001
            pass
        DB["clips"].append(c)
        added += 1
    if added:
        DB["clips"].sort(key=lambda c: c.get("created", 0), reverse=True)
        save_db()
        print(f"Recovered {added} clip(s) from the clips folder", flush=True)
    return added

# ---------------------------------------------------------------- worker
QUEUE: list[str] = []
LAST_TURN: dict = {}  # campaign id -> when it last had a video worked on
AMOUNTS = ("videos", "clips_per_video", "min_len", "max_len", "layout")


def amounts_for(cid: str) -> dict:
    """Each campaign keeps its own amounts. One that has none yet uses those of its last videos, then the defaults."""
    out = {k: DEFAULT_SETTINGS[k] for k in AMOUNTS}
    own = DB.get("camp_amounts", {}).get(cid)
    if own is None:
        own = next((j.get("settings") or {} for j in reversed(DB["jobs"]) if j.get("campaign") == cid and j.get("settings")), {})
    out.update({k: own[k] for k in AMOUNTS if own.get(k)})
    return out


def next_job() -> str | None:
    """Campaigns take turns, so a new one never waits behind another's long list."""
    with LOCK:
        best = None
        for jid in QUEUE:
            j = job(jid)
            turn = LAST_TURN.get(j["campaign"], 0) if j else 0
            if best is None or turn < best[0]:
                best = (turn, jid, j)
        if not best:
            return None
        QUEUE.remove(best[1])
        if best[2]:
            LAST_TURN[best[2]["campaign"]] = time.time()
        return best[1]


def jobs_to_show() -> tuple[list, dict]:
    """Every campaign's own videos (what's running, what's next, what finished lately) and how many each has left."""
    by: dict = {}
    for j in DB["jobs"]:
        by.setdefault(j.get("campaign"), []).append(j)
    show, left = [], {}
    for cid, js in by.items():
        run = [j for j in js if j["status"] in ("running", "cancelling")]
        wait = [j for j in js if j["status"] == "queued"]
        ended = [j for j in js if j["status"] not in ("running", "cancelling", "queued")]
        show += run + wait[:30] + ended[::-1][:20]
        if run or wait:
            left[cid] = {"running": len(run), "waiting": len(wait)}
    return show, left
WAKE = threading.Event()


def job(jid: str) -> dict | None:
    return next((j for j in DB["jobs"] if j["id"] == jid), None)


def assets_dir(camp_id: str) -> Path:
    """A campaign's branding files (banner, midroll/postroll, logos). Inside the clips folder, so a shared
    OneDrive / Google Drive clips folder carries them to every laptop."""
    return P.CLIP_DIR / "Campaign assets" / campaign_folder_name(camp_id)


def brand_settings(camp: dict) -> dict:
    out = {}
    ad = assets_dir(camp["id"])
    if camp.get("banner") and camp.get("banner_pos", "top") != "off" and (ad / camp["banner"]).exists():
        out["banner_path"] = str(ad / camp["banner"])
        out["banner_pos"] = camp.get("banner_pos", "top")
    if camp.get("postroll") and (ad / camp["postroll"]).exists():
        out["postroll_path"] = str(ad / camp["postroll"])
    return out


def update_campaign(cid: str, **fields):
    lst = campaigns()
    for x in lst:
        if x["id"] == cid:
            x.update(fields)
    write_campaigns_text(json.dumps(lst, indent=2), encoding="utf-8")


def auto_branding(cid: str, new_assets: list) -> str:
    """Turns on a banner / postroll found in a campaign's files, if the campaign has none yet."""
    camp = campaign_by_id(cid)
    if not new_assets:
        return ""
    guess = P.pick_branding([Path(a) for a in new_assets])
    fields, said = {}, []
    if guess["banner"] and not camp.get("banner"):
        fields.update(banner=guess["banner"], banner_pos=camp.get("banner_pos") or "top"); said.append(f"banner {guess['banner']}")
    if guess["postroll"] and not camp.get("postroll"):
        fields["postroll"] = guess["postroll"]; said.append(f"end video {guess['postroll']}")
    if fields:
        update_campaign(cid, **fields)
        return "Added to every clip from now on: " + " and ".join(said) + " (change it in the Campaigns tab)."
    return ""


def queue_footage(parent: dict, videos: list):
    with LOCK:
        for v in videos:
            nj = {"id": uuid.uuid4().hex[:8], "url": str(v), "title": Path(v).name, "campaign": parent["campaign"],
                  "settings": parent.get("settings", {}), "status": "queued", "progress": 0, "message": "Waiting", "created": time.time()}
            DB["jobs"].append(nj)
            QUEUE.append(nj["id"])
    WAKE.set()


# ---------------------------------------------------------------- Make clips for me: finds unused videos by itself
AUTO_READY = 10  # "keep going" stops while this many clips are waiting to be posted
AUTO_MIN_FREE = 5 * 1024 ** 3
AUTO_NOTE: dict = {}  # campaign id -> what happened last
AUTO_NEXT: dict = {}  # campaign id -> when to look again
AUTO_LOCK = threading.Lock()


def video_count(v) -> int:
    try:
        return max(1, min(100, int(v)))
    except (TypeError, ValueError):
        return DEFAULT_SETTINGS["videos"]


def remember_source(cid: str, url: str):
    camp = next((c for c in campaigns() if c["id"] == cid), None)
    page = P.channel_page(url)
    if camp and page and page not in [P.channel_page(s) for s in camp.get("sources", [])]:
        update_campaign(cid, sources=[*camp.get("sources", []), page])


def used_videos(cid: str) -> set:
    with LOCK:
        used = set(DB.get("auto_used", {}).get(cid, []))
        used |= {P.video_key(x["url"]) for x in DB["jobs"] if x.get("campaign") == cid}
        used |= {P.video_key(c.get("source_url") or "") for c in DB["clips"] if c.get("campaign") == cid}
    return used


def fresh_videos(cid: str, pages: list, count: int) -> list[dict]:
    """The next videos from these channel pages that this campaign hasn't used, taking turns between channels."""
    used, per_page, errors = used_videos(cid), [], []
    for page in pages:
        got: list = []
        try:
            for limit in (max(30, count), 200):
                items = [i for i in P.list_source(page, limit, DB["settings"]) if i.get("url")]
                got = [i for i in items if P.video_key(i["url"]) not in used and P.channel_page(i["url"]) is None]
                if len(got) >= count or len(items) < limit:
                    break
        except Exception as e:  # noqa: BLE001
            errors.append(e)
        # full streams take hours to download, so ready-made clips and normal videos go first
        got.sort(key=lambda i: (i.get("kind") == "stream", (i.get("duration") or 0) > 3 * 3600))
        per_page.append(got)
    if errors and not any(per_page):
        raise RuntimeError(friendly_error(errors[0]))
    out, seen = [], set()
    while len(out) < count and any(per_page):
        for got in per_page:
            if got and len(out) < count:
                it = got.pop(0)
                if P.video_key(it["url"]) not in seen:
                    seen.add(P.video_key(it["url"]))
                    out.append(it)
    return out


def queue_videos(cid: str, vids: list, settings: dict):
    with LOCK:
        used = DB.setdefault("auto_used", {}).setdefault(cid, [])
        for v in vids:
            nj = {"id": uuid.uuid4().hex[:8], "url": v["url"], "title": v.get("title") or v["url"], "campaign": cid,
                  "settings": settings, "status": "queued", "progress": 0, "message": "Waiting", "created": time.time()}
            DB["jobs"].append(nj)
            QUEUE.append(nj["id"])
            used.append(P.video_key(v["url"]))
    save_db()
    WAKE.set()


def auto_clip(cid: str, count: int, settings: dict | None = None) -> int:
    """Queues the campaign's next unused videos. Returns how many."""
    with AUTO_LOCK:
        camp = next((c for c in campaigns() if c["id"] == cid), None)
        if not camp:
            raise RuntimeError("That campaign no longer exists.")
        if shutil.disk_usage(P.DATA).free < AUTO_MIN_FREE:
            raise RuntimeError("Less than 5 GB is free on this PC. Free up some space first.")
        s = {**amounts_for(cid), **(settings or {})}
        with LOCK:
            pasted = [x["url"] for x in DB["jobs"] if x.get("campaign") == cid]
        links = [*camp.get("sources", []), *pasted]
        pages = list(dict.fromkeys(p for p in map(P.channel_page, links) if p))
        used = used_videos(cid)
        bundles = [u for u in camp.get("sources", []) if (P.DRIVE_RX.search(u) or P.DIRECT_RX.match(u) or P.DROPBOX_RX.match(u))
                   and P.video_key(u) not in used]
        if bundles:  # footage the campaign supplies comes first
            vids = [{"url": u, "title": "Campaign footage"} for u in bundles[:1]]
        elif pages:
            vids = fresh_videos(cid, pages, count)
        else:
            raise RuntimeError("This campaign has no channel to take videos from. Paste the creator's Twitch, YouTube or Kick "
                               "page in the box below once and press Find clips. It is remembered after that.")
        if vids:
            queue_videos(cid, vids, s)
        return len(vids)


@APP.post("/api/auto/<cid>")
def auto_start(cid):
    body = request.get_json(force=True) or {}
    try:
        n = auto_clip(cid, video_count(body.get("count") or amounts_for(cid)["videos"]), body.get("settings"))
    except Exception as e:  # noqa: BLE001
        return jsonify(error=str(e)[:400]), 400
    if not n:
        return jsonify(error="No unused videos left on this campaign's channels. Try again after their next upload or stream."), 400
    AUTO_NOTE.pop(cid, None)
    return jsonify(ok=True, queued=n)


@APP.post("/api/auto/<cid>/keep")
def auto_keep(cid):
    on = bool((request.get_json(force=True) or {}).get("on"))
    with LOCK:
        keep = DB.setdefault("auto_keep", {})
        if on:
            keep[cid] = True
        else:
            keep.pop(cid, None)
    AUTO_NOTE.pop(cid, None); AUTO_NEXT.pop(cid, None)
    save_db()
    return jsonify(ok=True)


def auto_tick(now: float | None = None):
    now = now or time.time()
    ids = {c["id"] for c in campaigns()}
    for cid in list(DB.get("auto_keep", {})):
        if cid not in ids or AUTO_NEXT.get(cid, 0) > now:
            continue
        with LOCK:
            if any(j["status"] in ("queued", "running", "cancelling") for j in DB["jobs"]):
                return
            ready = [c for c in DB["clips"] if c["campaign"] == cid and c.get("status") == "ready"]
            last = [j for j in DB["jobs"] if j["campaign"] == cid][-2:]
        if len(last) == 2 and all(j["status"] == "error" and now - j.get("finished", 0) < 1800 for j in last):
            AUTO_NOTE[cid] = "The last videos failed (see Progress), so it is waiting 30 minutes before trying more."
            continue  # don't burn through every video while something is wrong
        if sum(clip_path(c).exists() for c in ready) >= AUTO_READY:
            AUTO_NOTE[cid] = f"{AUTO_READY} or more clips are ready to post. It makes more once you've posted some."
            continue
        try:
            n = auto_clip(cid, 2)
            AUTO_NOTE[cid] = "" if n else "No unused videos right now. It looks again in 3 hours."
            AUTO_NEXT[cid] = now + (120 if n else 3 * 3600)
        except Exception as e:  # noqa: BLE001
            AUTO_NOTE[cid] = f"{str(e)[:300]} It tries again in 30 minutes."
            AUTO_NEXT[cid] = now + 1800


def auto_loop():
    time.sleep(20)
    while True:
        try:
            auto_tick()
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        time.sleep(20)


def process(j: dict):
    camp = campaign_by_id(j["campaign"])
    settings = {**DB["settings"], **j.get("settings", {}), **brand_settings(camp)}
    cancel = lambda: job(j["id"]) is None or job(j["id"])["status"] == "cancelling"  # noqa: E731

    def progress(msg, frac=None):
        with LOCK:
            j["message"] = msg
            if frac is not None:
                j["progress"] = round(frac, 3)
        if cancel():
            raise P.Cancelled()

    src_url = j["url"]
    progress("Starting", 0.01)
    if P.DRIVE_RX.search(src_url) or P.DIRECT_RX.match(src_url.strip()) or P.DROPBOX_RX.match(src_url.strip()):
        footage = P.DATA / "imports" / campaign_folder_name(camp["id"])
        if P.DRIVE_RX.search(src_url):
            got = P.drive_import(src_url, footage / "_incoming", progress, cancel)
            where = "Google Drive"
        else:
            where = "Dropbox" if P.DROPBOX_RX.match(src_url.strip()) else "that link"
            try:
                got = [P.direct_download(src_url.strip(), footage / "_incoming", progress, cancel)]
            except urllib.error.HTTPError as e:
                if where == "Dropbox":
                    raise RuntimeError(f"Dropbox refused the download ({e.code}). Make sure the link is shared as "
                                       "\"Anyone with the link\". Very large folders can't download as one zip: share "
                                       "the sub-folders or files instead.") from None
                raise
        progress("Unpacking", 0.92)
        res = P.unpack(got, footage, assets_dir(camp["id"]))
        shutil.rmtree(footage / "_incoming", ignore_errors=True)
        auto = auto_branding(camp["id"], res["assets"])
        queue_footage(j, res["videos"])
        bits = [f"{len(res['videos'])} video{'s' if len(res['videos']) != 1 else ''} to clip"]
        if res["assets"]:
            bits.append(f"{len(res['assets'])} branding file{'s' if len(res['assets']) != 1 else ''} (banner, roll videos)")
        if res["docs"]:
            bits.append(f"{len(res['docs'])} document{'s' if len(res['docs']) != 1 else ''}")
        j["title"] = f"From {where}: " + ", ".join(bits)
        msg = "Got " + ", ".join(bits) + "."
        if auto:
            msg += " " + auto
        if res["videos"]:
            msg += " Clipping the videos now."
        elif not res["assets"]:
            raise RuntimeError(f"Nothing usable came from {where} (no videos, zips or images).")
        progress(msg, 1.0)
        WAKE.set()
        return
    slug = P.kick_channel(src_url)
    if slug:
        progress(f"Looking up {slug}'s past streams and clips on Kick", 0.05)
        items = P.kick_list(slug, settings, 30)
        streams = [i for i in items if i["kind"] == "stream"]
        pick = streams[:1] or [i for i in items if i["kind"] == "clip"][:5]
        if not pick:
            raise RuntimeError(f"{slug} has no past streams or clips on Kick yet, and a channel page only works while they're live. "
                               "Try again after their next stream.")
        with LOCK:
            for it in pick:
                nj = {"id": uuid.uuid4().hex[:8], "url": it["url"], "title": it["title"], "campaign": j["campaign"],
                      "settings": j.get("settings", {}), "status": "queued", "progress": 0, "message": "Waiting", "created": time.time()}
                DB["jobs"].append(nj)
                QUEUE.append(nj["id"])
        what = "latest past stream" if streams else f"{len(pick)} most-viewed clip{'s' if len(pick) != 1 else ''}"
        j["title"] = f"Kick: {slug}"
        progress(f"Added {slug}'s {what}. To choose others, press Browse next to the channel in Campaign sources "
                 f"(or add kick.com/{slug} as a source).", 1.0)
        WAKE.set()
        return
    page = P.channel_page(src_url)
    if page:
        progress("Finding the best videos on that channel", 0.05)
        remember_source(camp["id"], src_url)
        vids = fresh_videos(camp["id"], [page], video_count(settings.get("videos")))
        if not vids:
            raise RuntimeError("Every video found on that channel has already been used for this campaign.")
        queue_videos(camp["id"], vids, j.get("settings", {}))
        j["title"] = "Channel: " + re.sub(r"^https?://(www\.)?|\?.*$", "", page)
        progress(f"Added {len(vids)} video{'s' if len(vids) != 1 else ''} from it. For more, press Make clips for me.", 1.0)
        return
    if re.match(r"^[a-zA-Z]:\\|^/|^\\\\", src_url) and not src_url.startswith("http"):
        path, meta = P.local_source(src_url)
    else:
        path, meta = P.download(src_url, settings, progress)
        wb = P.WORKING_BROWSER.get("name")
        if wb and DB["settings"].get("cookies_browser", "none") in ("", "none"):
            with LOCK:
                DB["settings"]["cookies_browser"] = wb  # use it straight away next time
            save_db()
    j["title"] = meta["title"]
    info = P.probe(path)
    if not info["w"]:
        raise RuntimeError("Downloaded file has no video stream.")
    dur = info["duration"] or meta.get("duration") or 0
    heat = P.heat_curve(meta.get("heatmap"), dur)
    n = int(settings["clips_per_video"])
    min_len, max_len = float(settings["min_len"]), float(settings["max_len"])
    bl = camp.get("brief_len") or [None, None]
    if bl[0] and min_len < bl[0] or bl[1] and max_len > bl[1]:  # stay inside what the brief allows
        lo, hi = max(min_len, bl[0] or 0), min(max_len, bl[1] or max_len)
        if hi - lo < 5:
            lo, hi = camp.get("clip_min") or lo, camp.get("clip_max") or hi
        progress(f"The brief wants {bl[0] or 0} to {bl[1] or 'any'} s clips: using {lo:g} to {hi:g} s", 0.05)
        min_len, max_len = float(lo), float(hi)
    silent = not info.get("audio", True)
    if silent:
        # video with no sound track (e.g. a "videoplayback" file saved from YouTube): pick by on-screen action
        progress("This video has no sound. Finding the most action-packed parts instead", 0.3)
        loud = P.motion_curve(path, dur)
        segs = []
    else:
        progress("Measuring audio", 0.3)
        wav = P.WORK_DIR / f"{path.stem}.wav"
        P.extract_audio(path, wav)
        loud = P.loudness(wav)
        windows = None
        if dur > 30 * 60:
            windows = P.find_windows(dur, loud, heat, max(6, n * 4), max_len + 20)
            progress(f"Long video: transcribing the {len(windows)} most promising parts", 0.3)
        segs = P.transcribe(wav, settings["whisper_model"], windows, progress, cancel, BR.glossary(camp.get("vocab") or []))
    segs = BR.fix_segments(segs, camp.get("vocab") or [])
    spoken = sum(len(s_["words"]) or len(s_["text"].split()) for s_ in segs)
    progress("Finding the best moments", 0.72)
    if dur and dur <= max_len + 3:
        # short source (e.g. a supplied trailer or gameplay clip): use the whole thing
        chosen = [{"start": 0.0, "end": float(dur), "text": " ".join(s_["text"] for s_ in segs), "score": 0,
                   "reasons": ["whole video (short source)"]}]
    elif not segs or spoken < dur * 0.4:
        # little or no talking (gameplay, trailers): go by loudness and rewatch data instead of speech
        length = max(min_len, min(max_len, (min_len + max_len) / 2))
        chosen = P.action_windows(dur, loud, heat, n, length)
        for c_ in chosen:
            c_["text"] = " ".join(s_["text"] for s_ in segs if s_["end"] > c_["start"] and s_["start"] < c_["end"])
            if silent:
                c_["reasons"] = ["most on-screen action", "SILENT: the source video has no sound"]
            elif not segs:
                c_["reasons"] = c_["reasons"] + ["no talking in this video"]
    else:
        cands = P.score_candidates(segs, loud, heat, min_len, max_len, camp.get("keywords", []))
        if settings.get("use_ollama") and settings.get("ollama_model"):
            progress("Asking the local AI to rate moments", 0.74)
            top = P.pick(cands, n * 3, gap=2)
            cands = P.ollama_rank(top, settings["ollama_model"], camp.get("look_for_short", ""))
        if settings.get("avoid_swearing", True):
            clean = [c_ for c_ in cands if not c_.get("sworn")]
            if clean:
                cands = clean
        chosen = P.pick(cands, n)
        if not chosen:
            # nothing starts and ends cleanly in that window: allow a little shorter and longer rather than give up
            lo, hi = max(5.0, min_len - 3), max(max_len + 10, min_len + 15)
            progress(f"No clean moments between {min_len:g} and {max_len:g} s; trying {lo:g} to {hi:g} s", 0.74)
            cands = P.score_candidates(segs, loud, heat, lo, hi, camp.get("keywords", []))
            if settings.get("avoid_swearing", True):
                cands = [c_ for c_ in cands if not c_.get("sworn")] or cands
            chosen = P.pick(cands, n)
            for c_ in chosen:
                c_["reasons"] = list(c_.get("reasons") or []) + [f"longer or shorter than {min_len:g} to {max_len:g} s: nothing fitted exactly"]
    if not chosen:
        raise RuntimeError(f"No complete moments between {min_len:g} and {max_len:g} seconds, even allowing a bit shorter or "
                           "longer. Try a wider length range, such as 15 to 45 seconds.")
    words = [w for s in segs for w in s["words"]]
    made = 0
    used_hooks: set = set()
    for k, c in enumerate(chosen):
        progress(f"Rendering clip {k + 1} of {len(chosen)}", 0.76 + 0.24 * k / len(chosen))
        # trim to word boundaries with a little air
        c["start"] = max(0.0, c["start"] - 0.15)
        c["end"] = min(dur or c["end"] + 0.3, c["end"] + 0.35)
        hook = c.get("ai_title") or (P.hook_line(c["text"], used_hooks) if c["text"].strip() else "")
        hook = safe_hook(hook, meta["title"], camp["name"])
        if hook in used_hooks:
            hook = f"{hook} part {k + 1}"
        used_hooks.add(hook)
        cid = uuid.uuid4().hex[:8]
        name = new_clip_relpath(camp["id"], hook)
        clip = {"id": cid, "job": j["id"], "campaign": camp["id"], "file": name, "thumb": f"{cid}.jpg",
                "source_title": meta["title"], "source_url": meta["url"], "source_path": str(path),
                "start": round(c["start"], 2), "end": round(c["end"], 2), "score": c["score"], "reasons": c["reasons"],
                "text": c["text"], "hook": hook, "caption": P.caption_text(hook, camp),
                "status": "ready", "posts": [], "created": time.time()}
        r = P.render_clip(path, info, clip, words, settings, clip_path(clip), thumb_path(clip))
        clip.update(r)
        clip["words"] = [w for w in words if clip["start"] - 1 <= w["s"] <= clip["end"] + 1]
        clip["src_w"], clip["src_h"] = info["w"], info["h"]
        with LOCK:
            DB["clips"].insert(0, clip)
        save_db()
        made += 1
    progress(f"Done: {made} clip{'s' if made != 1 else ''}" + (". Heads up: this video had no sound, so the clips are silent. "
             "If the campaign needs sound, get a copy of the video that has audio." if silent else ""), 1.0)


def worker():
    while True:
        WAKE.wait(1.0)
        WAKE.clear()
        while QUEUE:
            jid = next_job()
            j = job(jid)
            if not j or j["status"] != "queued":
                continue
            j["status"] = "running"
            save_db()
            try:
                process(j)
                j["status"] = "done"
            except P.Cancelled:
                j["status"], j["message"] = "stopped", "Stopped."
            except Exception as e:  # noqa: BLE001
                j["status"] = "error"
                j["message"] = friendly_error(e)
                j["interrupted"] = "INTERRUPTED" in str(e)
                traceback.print_exc()
            j["finished"] = time.time()
            save_db()


# ---------------------------------------------------------------- YouTube Studio batch + post watcher
def post_text(c: dict, camp: dict, platform: str) -> str:
    """The caption or description for one platform, with what the brief asks for: the account to tag there,
    credit to the talk it came from, and any link the description needs."""
    text = (c.get("caption") or P.caption_text(c.get("hook") or "", camp)).strip()
    fix = BR.fixer(camp.get("vocab") or [])
    text = fix(text)
    extra = []
    tag = (camp.get("mentions") or {}).get(platform)
    if tag and tag.lower() not in text.lower():
        extra.append(tag)
    if platform == "youtube":
        src = (c.get("source_title") or "").strip()
        if camp.get("credit_speaker") and src and src.lower() not in text.lower():
            extra.append("From: " + fix(src))
        for u in camp.get("desc_links") or []:
            if u not in text:
                extra.append(u)
    if not extra:
        return text
    body, tags = text, ""
    m = re.search(r"\n\n((?:#\w+\s*)+)$", text)
    if m:  # keep the hashtags last
        body, tags = text[:m.start()].rstrip(), m.group(1).strip()
    return "\n\n".join(x for x in (body, "\n".join(extra), tags) if x)


def yt_title(c: dict, camp: dict) -> str:
    tags = " ".join(t if t.startswith(("#", "@")) else "#" + t for t in camp.get("hashtags", []))
    base = BR.fixer(camp.get("vocab") or [])((c.get("hook") or c.get("source_title") or "Clip").strip().rstrip("."))
    title = f"{base} {tags}".strip()
    return title[:95]


def safe_filename(title: str) -> str:
    t = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", title).strip().rstrip(". ")
    return (t or "clip")[:120]


def _norm(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", re.sub(r"#\w+", " ", (t or "").lower())).strip()


def _channel_for(camp_id: str) -> str:
    acc = DB.setdefault("accounts", {}).get(camp_id, {})
    ch = (acc.get("yt_channel") or "").strip()
    if not ch and acc.get("handle"):
        ch = "@" + acc["handle"]
    if not ch:
        return ""
    m = re.search(r"youtube\.com/(channel/[\w-]+|c/[^/?#]+|user/[^/?#]+)", ch)
    if m:
        return "https://www.youtube.com/" + m.group(1)
    handle = re.sub(r"^.*youtube\.com/", "", ch.split("?")[0]).strip("/").split("/")[0].lstrip("@")
    return "https://www.youtube.com/@" + handle if handle else ""


def _norm_channel(u: str) -> str:
    m = re.search(r"youtube\.com/(@[^/?#]+|channel/[\w-]+|c/[^/?#]+|user/[^/?#]+)", u or "")
    return m.group(1).lower().lstrip("@").replace("channel/", "") if m else (u or "").lower().strip("@/ ")


def open_path(target: Path):
    if os.name == "nt":
        if target.is_file():
            subprocess.Popen(["explorer", "/select,", str(target)])
        else:
            os.startfile(str(target))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target if target.is_dir() else target.parent)])


@APP.post("/api/ytbatch")
def yt_batch():
    import shutil
    body = request.get_json(force=True) or {}
    camp = campaign_by_id(body.get("campaign"))
    want = set(body.get("ids") or [])
    with LOCK:
        pool = [c for c in DB["clips"] if c["campaign"] == camp["id"] and clip_path(c).exists()
                and not any(p.get("platform") == "YouTube Shorts" for p in c.get("posts", []))
                and (c["id"] in want if want else not c.get("yt_batch"))]
    pool = sorted(pool, key=lambda c: c.get("created", 0))[:15]
    if not pool:
        return jsonify(error="No new clips to batch for this campaign. Make more clips, or every clip is already in a batch."), 400
    folder = P.CLIP_DIR / campaign_folder_name(camp["id"]) / "YouTube uploads" / time.strftime("%Y-%m-%d %H%M")
    folder.mkdir(parents=True, exist_ok=True)
    used = set()
    for c in pool:
        title = yt_title(c, camp)
        name = safe_filename(title)
        n, k = name, 2
        while n.lower() in used:
            n = f"{name} {k}"; k += 1
        used.add(n.lower())
        shutil.copy2(clip_path(c), folder / f"{n}.mp4")
        with LOCK:
            c["yt_batch"] = str(folder); c["yt_title"] = title
    save_db()
    try:
        open_path(folder)
    except Exception:  # noqa: BLE001
        pass
    tags = " ".join(dict.fromkeys([*camp.get("hashtags", []), *camp.get("extra_tags", [])]))
    defaults = (f"Daily clips of {camp['name']}: {(camp.get('niche') or 'best moments').lower()}.\n"
                f"Fan clip channel, not affiliated with {camp['name']}.\n\n{tags}").strip()
    return jsonify(ok=True, count=len(pool), folder=str(folder), defaults=defaults,
                   tags=", ".join(t.lstrip("#") for t in [*camp.get("hashtags", []), *camp.get("extra_tags", [])]))


# ---------------------------------------------------------------- Whop drafts (upload the file + caption for approval)
WHOP_MAX_BYTES = 256 * 1024 * 1024


def whop_caption(c: dict, camp: dict) -> str:
    """The caption you'll post with, hashtags included, plus the account the brief asks you to tag."""
    fix = BR.fixer(camp.get("vocab") or [])
    hook = P.clean_text(fix((c.get("hook") or c.get("source_title") or "").strip()))
    tags = " ".join(dict.fromkeys(t if t.startswith(("#", "@")) else "#" + t for t in camp.get("hashtags", [])))
    plats = [p_ for p_ in ("youtube", "tiktok", "instagram", "x", "facebook") if (camp.get("mentions") or {}).get(p_)]
    tag = (camp.get("mentions") or {}).get(plats[0]) if plats else ""
    return " ".join(x for x in (hook, tag, tags) if x).strip()


def _whop_pool(camp_id: str, ids=None, include_done=False) -> list:
    with LOCK:
        pool = [c for c in DB["clips"] if c["campaign"] == camp_id and clip_path(c).exists()
                and c.get("status") != "rejected" and (include_done or not c.get("whop_draft"))]
    if ids:
        want = set(ids)
        pool = [c for c in pool if c["id"] in want]
    return sorted(pool, key=lambda c: c.get("created", 0))


@APP.get("/api/whop/queue")
def whop_queue():
    camp = campaign_by_id(request.args.get("campaign"))
    items = []
    for i, c in enumerate(_whop_pool(camp["id"], include_done=True), 1):
        try:
            size = clip_path(c).stat().st_size
        except OSError:
            size = 0
        items.append({"id": c["id"], "n": i, "hook": c.get("hook") or c.get("source_title") or "Clip",
                      "caption": whop_caption(c, camp), "file": c.get("file"), "size": size, "too_big": size > WHOP_MAX_BYTES,
                      "secs": round(float(c.get("end", 0)) - float(c.get("start", 0)), 1), "done": bool(c.get("whop_draft")),
                      "batch_n": c.get("whop_n")})
    return jsonify(items=items, left=sum(1 for x in items if not x["done"]), done=sum(1 for x in items if x["done"]))


@APP.post("/api/whop/mark")
def whop_mark():
    b = request.get_json(force=True) or {}
    with LOCK:
        for c in DB["clips"]:
            if c["id"] in set(b.get("ids") or []):
                if b.get("done", True):
                    c["whop_draft"] = time.time()
                else:
                    c.pop("whop_draft", None)
    save_db()
    return jsonify(ok=True)


WHOP_WAIT_DAYS = 7  # brands get 7 days; after that Content Rewards may review the clip itself


@APP.get("/api/whop/waiting")
def whop_waiting():
    """Drafts you've sent, across every campaign: still waiting on the brand, approved (post them), rejected."""
    now = time.time()
    by = {}
    with LOCK:
        names = {c["id"]: c for c in campaigns()}
        for c in DB["clips"]:
            if not c.get("whop_draft"):
                continue
            camp = names.get(c["campaign"]) or {"id": c["campaign"], "name": c["campaign"]}
            g = by.setdefault(camp["id"], {"campaign": camp["id"], "name": camp.get("name", ""), "url": camp.get("join_url", ""),
                                           "waiting": [], "approved": 0, "rejected": 0, "posted": 0})
            res = c.get("whop_result") or ""
            if res == "approved":
                g["approved"] += 1
                if c.get("status") in ("posted", "submitted"):
                    g["posted"] += 1
            elif res == "rejected":
                g["rejected"] += 1
            else:
                days = (now - float(c["whop_draft"])) / 86400
                g["waiting"].append({"id": c["id"], "hook": c.get("hook") or c.get("source_title") or "Clip",
                                     "n": c.get("whop_n"), "sent": c["whop_draft"], "days": round(days, 1),
                                     "late": days >= WHOP_WAIT_DAYS})
    out = []
    for g in by.values():
        g["waiting"].sort(key=lambda x: x["sent"])
        g["oldest_days"] = g["waiting"][0]["days"] if g["waiting"] else 0
        g["late"] = sum(1 for x in g["waiting"] if x["late"])
        out.append(g)
    out.sort(key=lambda g: (-g["late"], -g["oldest_days"]))
    return jsonify(campaigns=out, waiting=sum(len(g["waiting"]) for g in out), late=sum(g["late"] for g in out),
                   approved=sum(g["approved"] for g in out), limit_days=WHOP_WAIT_DAYS)


@APP.post("/api/whop/result")
def whop_result():
    """Approved / rejected / back to waiting, for one clip, a few, or every waiting draft in a campaign."""
    b = request.get_json(force=True) or {}
    res = b.get("result") or ""
    if res not in ("approved", "rejected", "waiting"):
        return jsonify(error="Pick approved, rejected or waiting."), 400
    ids = set(b.get("ids") or [])
    n = 0
    with LOCK:
        for c in DB["clips"]:
            if not c.get("whop_draft"):
                continue
            if c["id"] in ids or (b.get("campaign") and c["campaign"] == b["campaign"] and not c.get("whop_result")):
                if res == "waiting":
                    c.pop("whop_result", None)
                else:
                    c["whop_result"], c["whop_result_at"] = res, time.time()
                n += 1
    save_db()
    return jsonify(ok=True, changed=n)


def _whop_files(camp, pool):
    """(clip, file name, caption) with numbered names that match the list: "01 - Your AI agent sounds sure.mp4"."""
    out, used = [], set()
    allc = _whop_pool(camp["id"], include_done=True)
    pos = {x["id"]: i for i, x in enumerate(allc, 1)}  # the same number as in the list on screen
    width = max(2, len(str(len(allc))))
    for c in pool:
        i = pos.get(c["id"], 0)
        base = safe_filename(BR.fixer(camp.get("vocab") or [])(c.get("hook") or "Clip"))[:70]
        name = f"{str(i).zfill(width)} - {base}"
        k = 2
        while name.lower() in used:
            name = f"{str(i).zfill(width)} - {base} {k}"; k += 1
        used.add(name.lower())
        out.append((c, name + ".mp4", whop_caption(c, camp)))
    return out


@APP.post("/api/whop/folder")
def whop_folder():
    """Copies the next clips to a folder, numbered like the list, with captions.txt beside them."""
    import shutil
    b = request.get_json(force=True) or {}
    camp = campaign_by_id(b.get("campaign"))
    pool = _whop_pool(camp["id"], b.get("ids"))[: int(b.get("count") or 20)]
    if not pool:
        return jsonify(error="No clips left to submit for this campaign."), 400
    folder = P.CLIP_DIR / campaign_folder_name(camp["id"]) / "Whop drafts" / time.strftime("%Y-%m-%d %H%M")
    folder.mkdir(parents=True, exist_ok=True)
    lines = []
    for c, name, cap in _whop_files(camp, pool):
        shutil.copy2(clip_path(c), folder / name)
        lines.append(f"{name}\n{cap}\n")
        with LOCK:
            c["whop_n"] = name.split(" - ")[0]
    (folder / "captions.txt").write_text("\n".join(lines), encoding="utf-8")
    save_db()
    if _is_local_request():
        try:
            open_path(folder)
        except Exception:  # noqa: BLE001
            pass
    return jsonify(ok=True, count=len(pool), folder=str(folder), ids=[c["id"] for c in pool])


@APP.get("/api/whop/zip")
def whop_zip():
    """The same batch as one zip download (for a phone or another laptop)."""
    import zipfile
    import tempfile
    camp = campaign_by_id(request.args.get("campaign"))
    ids = [x for x in (request.args.get("ids") or "").split(",") if x]
    pool = _whop_pool(camp["id"], ids or None)[: int(request.args.get("count") or 20)]
    if not pool:
        return jsonify(error="No clips left to submit for this campaign."), 400
    tmp = Path(tempfile.mkdtemp(prefix="whop_")) / f"{safe_filename(camp['name'])} Whop drafts.zip"
    lines = []
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as z:
        for c, name, cap in _whop_files(camp, pool):
            z.write(clip_path(c), name)
            lines.append(f"{name}\n{cap}\n")
            with LOCK:
                c["whop_n"] = name.split(" - ")[0]
        z.writestr("captions.txt", "\n".join(lines))
    save_db()
    from flask import send_file
    return send_file(tmp, as_attachment=True, download_name=tmp.name)


def _whop_campaign(cr: str):
    """The Clip Engine campaign for a Whop campaign page (its id is in the link you added it from)."""
    for c in campaigns():
        if cr and cr in (c.get("join_url") or ""):
            return c
    return None


@APP.get("/api/whop/next")
def whop_next():
    """For the browser helper on Whop: the next clip to submit as a draft, with its caption and account."""
    cr = request.args.get("cr", "")
    camp = _whop_campaign(cr) if cr else campaign_by_id(request.args.get("campaign") or DB.get("campaign"))
    if not camp:  # never fill drafts for a different campaign than the Whop page you're on
        return jsonify(unmatched=True, error="This Whop campaign isn't in Clip Engine. Add it from New campaigns "
                                             "(or press Update there), then reload this page.")
    skip = set(x for x in (request.args.get("skip") or "").split(",") if x)
    allc = _whop_pool(camp["id"], include_done=True)
    pos = {x["id"]: i for i, x in enumerate(allc, 1)}
    pool = [c for c in _whop_pool(camp["id"]) if c["id"] not in skip
            and clip_path(c).stat().st_size <= WHOP_MAX_BYTES]
    if not pool:
        return jsonify(done=True, campaign=camp["name"], left=0)
    c = pool[0]
    st = YT.overview([camp["id"]]).get(camp["id"]) or {}
    account = (st.get("channel") if st.get("own") else "") or (DB.get("accounts", {}).get(camp["id"], {}).get("handle") or "")
    name = _whop_files(camp, [c])[0][1]
    return jsonify(id=c["id"], n=pos.get(c["id"]), caption=whop_caption(c, camp), name=name, account=account,
                   file="/clips/" + "/".join(urllib.parse.quote(x) for x in re.split(r"[\\/]", c["file"])),
                   left=len(pool), campaign=camp["name"], matched=bool(_whop_campaign(request.args.get("cr", ""))))


@APP.get("/whop.user.js")
def whop_userscript():
    from flask import Response
    js = (P.APP_DIR / "static" / "whop.user.js").read_text(encoding="utf-8").replace("__PORT__", str(RUN_PORT))
    return Response(js, mimetype="text/javascript")


def match_posts(camp_id: str) -> dict:
    """Finds this campaign's clips on your public channel and fills in their post links."""
    url = _channel_for(camp_id)
    if not url:
        return {"error": "Add your YouTube channel (handle or link) first."}
    camp = campaign_by_id(camp_id)
    srcs = {_norm_channel(u) for u in camp.get("sources", []) if "youtube.com" in u}
    if _norm_channel(url) in srcs:
        return {"error": f"That's {camp['name']}'s own channel, the one you clip FROM. Put the channel YOU upload your clips to here (your clip channel, e.g. @{_campaign_names(camp)['handles'][0]})."}
    try:
        items = P.list_source(url + "/shorts", 40, DB["settings"])
    except Exception as e:  # noqa: BLE001
        return {"error": friendly_error(e)}
    found = 0
    with LOCK:
        waiting = [c for c in DB["clips"] if c["campaign"] == camp_id
                   and not any(p.get("platform") == "YouTube Shorts" for p in c.get("posts", []))]
        taken = {p.get("url") for c in DB["clips"] for p in c.get("posts", [])}
        for it in items:
            if not it.get("id"):
                continue
            link = f"https://www.youtube.com/shorts/{it['id']}"
            if link in taken:
                continue
            t = _norm(it.get("title"))
            if not t:
                continue
            for c in waiting:
                h = _norm(c.get("yt_title") or c.get("hook"))
                if h and (h == t or (len(h) > 12 and (h in t or t in h))):
                    c["posts"].append({"platform": "YouTube Shorts", "url": link, "at": time.time(), "auto": True})
                    c["status"] = "posted"
                    waiting.remove(c); taken.add(link); found += 1
                    break
    if found:
        save_db()
    unmatched = [it.get("title") for it in items if it.get("id") and f"https://www.youtube.com/shorts/{it['id']}" not in taken][:5]
    with LOCK:
        DB.setdefault("watch", {})[camp_id] = {"checked": time.time(), "found": found, "channel": url}
    return {"found": found, "checked": len(items), "channel": url, "waiting": len(waiting), "unmatched": unmatched}


@APP.post("/api/clips/move")
def move_clips():
    body = request.get_json(force=True) or {}
    src, dst = body.get("from"), body.get("to")
    if not src or not dst or src == dst:
        return jsonify(error="Pick two different campaigns."), 400
    camp = campaign_by_id(dst)
    n = 0
    with LOCK:
        for c in DB["clips"]:
            if c["campaign"] == src:
                c["campaign"] = dst
                try:
                    if clip_path(c).exists():
                        rel = new_clip_relpath(dst, c.get("hook") or "Clip")
                        shutil.move(str(clip_path(c)), str(P.CLIP_DIR / rel))
                        c["file"] = rel
                except Exception:  # noqa: BLE001
                    traceback.print_exc()
                c["caption"] = P.caption_text(c.get("hook") or "", camp)
                c.pop("yt_batch", None); c.pop("yt_title", None)
                n += 1
    save_db()
    return jsonify(ok=True, moved=n)


@APP.post("/api/ytmatch")
def yt_match():
    body = request.get_json(force=True) or {}
    cid = body.get("campaign") or DB.get("campaign")
    if body.get("channel") is not None:
        with LOCK:
            DB.setdefault("accounts", {}).setdefault(cid, {})["yt_channel"] = body["channel"].strip()
        save_db()
    r = match_posts(cid)
    return (jsonify(error=r["error"]), 400) if r.get("error") else jsonify(r)


@APP.get("/api/ytwatch")
def yt_watch_state():
    cid = request.args.get("campaign") or DB.get("campaign")
    acc = DB.setdefault("accounts", {}).get(cid, {})
    w = DB.get("watch", {}).get(cid, {})
    waiting = sum(1 for c in DB["clips"] if c["campaign"] == cid and c.get("yt_batch")
                  and not any(p.get("platform") == "YouTube Shorts" for p in c.get("posts", [])))
    return jsonify(channel=acc.get("yt_channel") or ("@" + acc["handle"] if acc.get("handle") else ""),
                   resolved=_channel_for(cid), last=w, waiting=waiting)


def watcher():
    """Every 3 minutes, look for newly posted Shorts for clips that are waiting in an upload batch."""
    while True:
        time.sleep(180)
        try:
            camps = {c["campaign"] for c in DB["clips"] if c.get("yt_batch")
                     and not any(p.get("platform") == "YouTube Shorts" for p in c.get("posts", []))}
            for cid in camps:
                if _channel_for(cid):
                    match_posts(cid)
        except Exception:  # noqa: BLE001
            traceback.print_exc()


def friendly_error(e: Exception) -> str:
    s = str(e)
    if "INTERRUPTED: " in s:
        return "T" + s.split("INTERRUPTED: ", 1)[1][1:]
    low = s.lower()
    if "sign in to confirm" in low or "not a bot" in low:
        return ("YouTube blocked the download and none of your browsers' sign-ins worked. Fix: open Firefox, sign in to YouTube, "
                "close Firefox, then press Retry. (Chrome, Edge and Brave lock their sign-ins, so Firefox is the reliable one. "
                "Or use a cookies.txt file in Settings.)")
    if "instagram" in low and ("login" in low or "rate-limit" in low):
        return ("Instagram only lets signed-in people download reels. One-time fix: install Firefox, sign in to Instagram in it, then press "
                "Retry (Clip Engine finds the Firefox sign-in by itself). Chrome, Edge and Brave lock their sign-ins, so it has to be Firefox.")
    if "tiktok" in low and ("unexpected response" in low or "unable to extract" in low or "blocked" in low):
        return "TikTok blocked the download. TikTok often stops downloaders: if this is footage you're meant to clip, ask the campaign for the original file, then drag it in."
    if "instagram" in low and ("login" in low or "rate" in low or "unable" in low or "unexpected" in low or "not available" in low):
        return ("Instagram only lets signed-in people download reels. One-time fix: install Firefox, sign in to Instagram in it, then press "
                "Retry (Clip Engine finds the Firefox sign-in by itself). Chrome, Edge and Brave lock their sign-ins, so it has to be Firefox.")
    if "not currently live" in low or "is offline" in low:
        return "That channel isn't live right now. Paste a link to one of their past streams or clips instead, or press Browse next to the channel."
    if "unsupported url" in low and re.search(r"(x|twitter)\.com/\w+/?($|\?)", low):
        return "That's an X profile page, not a video. Open it, pick a post with a video, and paste that post's link (x.com/name/status/...)."
    if "unsupported url" in low:
        return "That site or link type isn't supported. Paste a direct video, VOD or clip link."
    if "private" in low:
        return "That video is private or removed."
    return s[:400]


# ---------------------------------------------------------------- routes
@APP.get("/")
def index():
    return send_from_directory(P.APP_DIR / "static", "index.html")


# ---------------------------------------------------------------- other devices (phone, other laptops)
# Clip Engine listens on the whole network, but only this computer gets in without signing in. Every other device
# signs in once with the password set on this computer, then gets the same app.
import hashlib as _hl
import hmac as _hmac
import secrets as _secrets
_LOGIN_FAILS: dict = {}


def _is_local_request() -> bool:
    return request.remote_addr in ("127.0.0.1", "::1") and not request.headers.get("X-Forwarded-For")


def _pw_hash(pw: str, salt: str | None = None) -> str:
    salt = salt or _secrets.token_hex(16)
    return "pbkdf2$200000$" + salt + "$" + _hl.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 200000).hex()


def _pw_ok(pw: str) -> bool:
    stored = DB.get("remote", {}).get("pw") or ""
    try:
        _, it, salt, h = stored.split("$")
    except ValueError:
        return False
    return _hmac.compare_digest(_hl.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), int(it)).hex(), h)


def _session_ok() -> bool:
    tok = request.cookies.get("ce_s") or ""
    if not tok:
        return False
    sess = DB.get("remote", {}).get("sessions", {}).get(_hl.sha256(tok.encode()).hexdigest())
    if not sess:
        return False
    if time.time() - sess.get("last", 0) > 300:
        sess["last"] = time.time()
    return True


LOGIN_PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Clip Engine</title><body style="font:17px/1.5 system-ui;max-width:420px;margin:12vh auto;padding:0 18px;color:#111">
<div style="font:800 34px system-ui;letter-spacing:.5px"><span style="background:#f2c200;padding:0 6px">CLIP</span> ENGINE</div>
{body}</body>"""


@APP.before_request
def _require_sign_in():
    if _is_local_request() or request.path in ("/login", "/api/build") or request.path.startswith("/oauth/"):
        return None
    if _session_ok():
        return None
    if request.path.startswith("/api/"):
        return jsonify(error="Sign in to Clip Engine on this device first (reload the page)."), 401
    from flask import redirect
    return redirect("/login")


@APP.route("/login", methods=["GET", "POST"])
def remote_login():
    from flask import make_response, redirect
    if not DB.get("remote", {}).get("pw"):
        return LOGIN_PAGE.format(body="<h2>Set a password first</h2><p>On the computer Clip Engine runs on, open "
                                 "<b>Settings → Your devices</b> and set a password. Then reload this page.</p>")
    msg = ""
    if request.method == "POST":
        ip = request.remote_addr or "?"
        fails = [t for t in _LOGIN_FAILS.get(ip, []) if time.time() - t < 300]
        if len(fails) >= 8:
            msg = "Too many wrong passwords. Wait 5 minutes and try again."
        elif _pw_ok(request.form.get("password", "")):
            tok = _secrets.token_urlsafe(32)
            name = (request.form.get("device") or request.headers.get("User-Agent", "")[:80]).strip()[:80]
            with LOCK:
                DB.setdefault("remote", {}).setdefault("sessions", {})[_hl.sha256(tok.encode()).hexdigest()] = {
                    "created": time.time(), "last": time.time(), "device": name, "ip": ip}
            save_db()
            _LOGIN_FAILS.pop(ip, None)
            resp = make_response(redirect("/"))
            resp.set_cookie("ce_s", tok, max_age=365 * 86400, httponly=True, samesite="Lax")
            return resp
        else:
            fails.append(time.time()); _LOGIN_FAILS[ip] = fails
            time.sleep(1)
            msg = "That password isn't right."
    return LOGIN_PAGE.format(body=f"""<p>Sign in to use Clip Engine on this device. You only do this once.</p>
<form method="post"><input type="password" name="password" placeholder="Clip Engine password" autofocus
 style="width:100%;font-size:18px;padding:12px;border:2px solid #111;border-radius:8px;box-sizing:border-box">
<button style="margin-top:12px;width:100%;font:800 18px system-ui;padding:12px;background:#f2c200;border:2px solid #111;border-radius:8px">SIGN IN</button>
</form><p style="color:#b00">{html.escape(msg)}</p>""")


def _local_addresses() -> list:
    """This computer's addresses other devices can use (Tailscale ones first)."""
    import socket
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    try:
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); sk.connect(("8.8.8.8", 80)); ips.add(sk.getsockname()[0]); sk.close()
    except OSError:
        pass
    out = []
    for ip in sorted(ips):
        if ip.startswith("127."):
            continue
        a, b = (int(x) for x in ip.split(".")[:2])
        kind = "tailscale" if a == 100 and 64 <= b <= 127 else "home network"
        out.append({"url": f"http://{ip}:{RUN_PORT}", "kind": kind})
    out.sort(key=lambda x: x["kind"] != "tailscale")
    try:
        import socket as _s
        out.append({"url": f"http://{_s.gethostname().lower()}:{RUN_PORT}", "kind": "name (works with Tailscale)"})
    except OSError:
        pass
    return out


def _startup_cmd():
    exe = sys.executable
    return f'"{exe}" --background' if getattr(sys, "frozen", False) else None


def _startup_get() -> bool:
    if os.name != "nt" or not _startup_cmd():
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as k:
            return bool(winreg.QueryValueEx(k, "ClipEngine")[0])
    except OSError:
        return False


def _startup_set(on: bool) -> None:
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, "ClipEngine", 0, winreg.REG_SZ, _startup_cmd())
        else:
            try:
                winreg.DeleteValue(k, "ClipEngine")
            except OSError:
                pass


@APP.get("/api/devices")
def devices_get():
    sess = DB.get("remote", {}).get("sessions", {})
    me = _hl.sha256((request.cookies.get("ce_s") or "").encode()).hexdigest()
    return jsonify(has_password=bool(DB.get("remote", {}).get("pw")), local=_is_local_request(),
                   addresses=_local_addresses(), startup=_startup_get(), startup_possible=bool(_startup_cmd()) and os.name == "nt",
                   devices=[{"id": k[:12], "device": v.get("device"), "last": v.get("last"), "ip": v.get("ip"), "me": k == me}
                            for k, v in sorted(sess.items(), key=lambda kv: -kv[1].get("last", 0))])


@APP.post("/api/devices")
def devices_set():
    b = request.get_json(force=True) or {}
    if "password" in b:
        pw = str(b.get("password") or "")
        if len(pw) < 6:
            return jsonify(error="Use at least 6 characters."), 400
        with LOCK:
            r = DB.setdefault("remote", {})
            r["pw"] = _pw_hash(pw)
            if b.get("sign_out_others"):
                me = _hl.sha256((request.cookies.get("ce_s") or "").encode()).hexdigest()
                r["sessions"] = {k: v for k, v in r.get("sessions", {}).items() if k == me}
        save_db()
    if b.get("sign_out"):
        with LOCK:
            sess = DB.setdefault("remote", {}).setdefault("sessions", {})
            for k in [k for k in sess if k.startswith(str(b["sign_out"]))]:
                sess.pop(k, None)
        save_db()
    if "startup" in b:
        if not _startup_cmd() or os.name != "nt":
            return jsonify(error="Only the Windows app can start with Windows."), 400
        try:
            _startup_set(bool(b["startup"]))
        except OSError as e:
            return jsonify(error=f"Couldn't change it: {e}"), 400
    return devices_get()


@APP.get("/clips/<path:name>")
def clip_file(name):
    return send_from_directory(P.CLIP_DIR, name)


@APP.get("/thumbs/<name>")
def thumb_file(name):
    name = Path(name).name
    if not (P.THUMB_DIR / name).exists():
        c = clip_by_id(Path(name).stem)
        if c and clip_path(c).exists():  # made on another computer: make its thumbnail here
            try:
                subprocess.run([P.FFMPEG, "-y", "-ss", "1.0", "-i", str(clip_path(c)), "-frames:v", "1", "-vf", "scale=360:-2",
                                str(P.THUMB_DIR / name)], capture_output=True, creationflags=P._NO_WINDOW, timeout=60)
            except Exception:  # noqa: BLE001
                pass
    return send_from_directory(P.THUMB_DIR, name)


@APP.get("/api/state")
def state():
    try:
        with LOCK:
            clips = [{**{k: v for k, v in c.items() if k != "words"}, "here": clip_path(c).exists()} for c in DB["clips"]]
            shown, left = jobs_to_show()
            return jsonify({"jobs": shown, "left": left, "amounts": {c["id"]: amounts_for(c["id"]) for c in campaigns()}, "clips": clips, "settings": DB["settings"], "campaign": DB.get("campaign"),
                            "campaigns": campaigns(), "can_caption": P.CAN_CAPTION, "now": time.time(),
                            "auto_keep": DB.get("auto_keep", {}), "auto_note": AUTO_NOTE,
                            "data_dir": str(P.DATA), "version": APP_VERSION})
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        return jsonify(error=f"Clip Engine hit a problem loading your data: {str(e)[:200]}"), 500


def _update_busy() -> bool:
    """True while clips are being made or uploaded: updating then would interrupt them."""
    with LOCK:
        if any(j.get("status") in ("running", "queued") for j in DB.get("jobs", [])):
            return True
        return any((c.get("yt_upload") or {}).get("state") == "uploading" for c in DB.get("clips", []))


UPDATE_SOON = threading.Event()  # someone asked to update: do it the moment the current clips finish


def _busy_count() -> int:
    with LOCK:
        return sum(1 for j in DB.get("jobs", []) if j.get("status") in ("running", "queued"))


def auto_update_loop():
    """Checks GitHub every 20 minutes and installs a new version by itself once nothing is running.
    The open page notices the restart and reloads, so there is nothing to click or download."""
    UPDATE_SOON.wait(60)
    while True:
        wait = 20 * 60
        try:
            if (DB["settings"].get("auto_update", True) or UPDATE_SOON.is_set()) and UPDATE_SERVICE.can_update() \
                    and UPDATE_SERVICE.status().get("phase") not in ("downloading", "installing"):
                st = UPDATE_SERVICE.check(force=True)
                if st.get("available"):
                    if _update_busy():
                        wait = 30 if UPDATE_SOON.is_set() else 2 * 60  # try again soon, once the current jobs finish
                    else:
                        print(f"Updating Clip Engine to build {st.get('latest')}", flush=True)
                        UPDATE_SERVICE.start()
                else:
                    UPDATE_SOON.clear()
        except Exception:  # noqa: BLE001  offline or GitHub busy: try again later
            pass
        UPDATE_SOON.wait(wait) if not UPDATE_SOON.is_set() else time.sleep(wait)


@APP.get("/api/busy")
def busy_now():
    """For the installer: are clips being made, so installing now would stop them?"""
    return jsonify(busy=_update_busy(), jobs=_busy_count(), can_update_itself=UPDATE_SERVICE.can_update())


@APP.post("/api/update/soon")
def update_soon():
    """Update as soon as the current clips finish (from the installer, or Update while clips run)."""
    if not UPDATE_SERVICE.can_update():
        return jsonify(ok=False, error="This copy can't update itself"), 409
    UPDATE_SOON.set()
    return jsonify(ok=True, jobs=_busy_count())


@APP.get("/api/build")
def build_number():
    r = jsonify(build=BUILD, version=APP_VERSION, phase=UPDATE_SERVICE.status().get("phase"), port=RUN_PORT)
    r.headers["Access-Control-Allow-Origin"] = "*"  # only the build number: lets an old tab find the new address
    return r


@APP.get("/api/update/check")
def update_check():
    """Check GitHub on demand; the browser calls this on launch and periodically."""
    try:
        out = UPDATE_SERVICE.check(force=request.args.get("force") == "1")
        out["auto"] = bool(DB["settings"].get("auto_update", True))
        out["portable"] = UPDATE_SERVICE.is_portable()
        out["busy"] = _update_busy()
        return jsonify(out)
    except Exception as e:  # offline or rate limited: keep ClipEngine working
        return jsonify(installed=UPDATE_SERVICE.is_installed(), available=False,
                       build=BUILD, error=f"Update check unavailable: {str(e)[:140]}")


@APP.get("/api/update/status")
def update_status():
    return jsonify(UPDATE_SERVICE.status())


@APP.post("/api/update/install")
def update_install():
    """Only update an idle installed app. No client-supplied download URL."""
    origin = request.headers.get("Origin", "")
    if origin not in (f"http://127.0.0.1:{RUN_PORT}", f"http://{request.host}"):
        return jsonify(error="Update requests must come from the local ClipEngine window"), 403
    if _update_busy():
        UPDATE_SOON.set()
        return jsonify(ok=True, waiting=True, jobs=_busy_count())
    result = UPDATE_SERVICE.start()
    return (jsonify(result), 200) if result["ok"] else (jsonify(error=result["error"]), 409)


@APP.get("/api/ollama")
def ollama():
    return jsonify({"models": P.ollama_available()})


@APP.post("/api/settings")
def set_settings():
    body = request.get_json(force=True) or {}
    with LOCK:
        new = {k: v for k, v in body.get("settings", {}).items() if k in DEFAULT_SETTINGS}
        if body.get("campaign"):
            mine = {k: new.pop(k) for k in AMOUNTS if k in new}
            if mine:
                DB.setdefault("camp_amounts", {})[body["campaign"]] = {**amounts_for(body["campaign"]), **mine}
        DB["settings"].update(new)
        if body.get("campaign"):
            DB["campaign"] = body["campaign"]
    save_db()
    return jsonify(ok=True)


@APP.post("/api/campaigns")
def save_campaigns():
    body = request.get_json(force=True)
    if not isinstance(body, list) or not body:
        return jsonify(error="Expected a list of campaigns"), 400
    write_campaigns_text(json.dumps(body, indent=2), encoding="utf-8")
    return jsonify(ok=True)


@APP.post("/api/list")
def list_src():
    body = request.get_json(force=True)
    try:
        return jsonify(items=P.list_source(body["url"], int(body.get("limit", 15)), DB["settings"]))
    except Exception as e:  # noqa: BLE001
        return jsonify(error=friendly_error(e)), 400


@APP.post("/api/upload")
def upload_video():
    """Receives a video dragged into the page and saves it under ClipEngine data/imports."""
    name = Path(request.args.get("name") or "video.mp4").name
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name).strip() or "video.mp4"
    dest_dir = P.DATA / "imports"
    if request.args.get("campaign"):
        dest_dir = dest_dir / campaign_folder_name(request.args["campaign"])
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / name
    stem, suf, k = dest.stem, dest.suffix, 2
    while dest.exists():
        dest = dest_dir / f"{stem} ({k}){suf}"; k += 1
    with open(dest, "wb") as fh:
        while True:
            chunk = request.stream.read(4 * 1024 * 1024)
            if not chunk:
                break
            fh.write(chunk)
    if dest.stat().st_size == 0:
        dest.unlink(missing_ok=True)
        return jsonify(error="That file was empty."), 400
    cid = request.args.get("campaign")
    if dest.suffix.lower() == ".zip" or (cid and dest.suffix.lower() in P.IMAGE_EXT):
        try:
            res = P.unpack([dest], dest_dir / dest.stem if dest.suffix.lower() == ".zip" else dest_dir,
                           assets_dir(cid) if cid else P.DATA / "imports" / "_assets")
        except Exception as e:  # noqa: BLE001
            dest.unlink(missing_ok=True)
            return jsonify(error=f"Couldn't open that file: {str(e)[:150]}"), 400
        note = auto_branding(cid, res["assets"]) if cid else ""
        if not res["videos"] and not res["assets"]:
            return jsonify(error="That zip has no videos or images in it."), 400
        return jsonify(paths=[str(v) for v in res["videos"]], assets=len(res["assets"]), note=note)
    return jsonify(path=str(dest), paths=[str(dest)])


@APP.post("/api/pickfiles")
def pick_files():
    """Opens the normal Windows 'choose files' box on this PC and returns the chosen video paths."""
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk(); root.withdraw(); root.attributes("-topmost", True)
        paths = filedialog.askopenfilenames(parent=root, title="Choose video files for Clip Engine",
                                            filetypes=[("Videos", "*.mp4 *.mov *.mkv *.webm *.avi *.m4v"), ("All files", "*.*")])
        root.destroy()
    except Exception as e:  # noqa: BLE001
        return jsonify(error=f"Couldn't open the file chooser ({str(e)[:120]}). Paste the file paths instead."), 500
    return jsonify(paths=list(paths))


@APP.post("/api/jobs")
def add_jobs():
    body = request.get_json(force=True)
    urls = [u.strip() for u in body.get("urls", []) if u.strip()]
    if not urls:
        return jsonify(error="Add at least one link or file path."), 400
    share = [u for u in urls if re.search(r"frame\.io|f\.io/|dropbox\.com|wetransfer|mega\.nz|onedrive|sharepoint|box\.com", u, re.I)
             and not P.DIRECT_RX.match(u) and not P.DROPBOX_RX.match(u)]
    if share:
        return jsonify(error="That's a download page (Frame.io, WeTransfer…), not a video. Download the files to your PC first, "
                             "then drag them (or the zip) into Clip Engine. Google Drive and Dropbox links work directly."), 400
    profiles = [u for u in urls if re.match(r"^https?://(www\.)?(x|twitter)\.com/[\w]+/?(\?.*)?$", u, re.I)
                or re.match(r"^https?://(www\.)?instagram\.com/(?!reel|reels|p|tv|stories)[\w.]+/?(\?.*)?$", u, re.I)
                or re.match(r"^https?://(www\.)?tiktok\.com/@[\w.]+/?(\?.*)?$", u, re.I)]
    if profiles:
        return jsonify(error=f"{profiles[0]} is a profile page, not a video. Open it, pick a post with a video, and paste that "
                             "post's link instead (x.com/name/status/..., instagram.com/reel/..., tiktok.com/@name/video/...)."), 400
    made = []
    with LOCK:
        for u in urls:
            j = {"id": uuid.uuid4().hex[:8], "url": u, "title": u, "campaign": body.get("campaign") or campaigns()[0]["id"],
                 "settings": body.get("settings", {}), "status": "queued", "progress": 0, "message": "Waiting", "created": time.time()}
            DB["jobs"].append(j)
            QUEUE.append(j["id"])
            made.append(j["id"])
    save_db()
    WAKE.set()
    return jsonify(ok=True, jobs=made)


@APP.post("/api/jobs/retry-failed")
def jobs_retry_failed():
    """Puts every failed or stopped video of a campaign back in the queue."""
    camp = (request.get_json(force=True) or {}).get("campaign")
    n = 0
    with LOCK:
        for j in DB["jobs"]:
            if j["status"] in ("error", "stopped") and (not camp or j.get("campaign") == camp):
                j.update(status="queued", progress=0, message="Waiting")
                if j["id"] not in QUEUE:
                    QUEUE.append(j["id"])
                n += 1
    WAKE.set()
    save_db()
    return jsonify(ok=True, count=n)


@APP.post("/api/jobs/<jid>/<action>")
def job_action(jid, action):
    with LOCK:
        j = job(jid)
        if not j:
            return jsonify(error="Not found"), 404
        if action == "cancel":
            if j["status"] == "queued":
                j["status"], j["message"] = "stopped", "Stopped."
            elif j["status"] == "running":
                j["status"] = "cancelling"
        elif action == "retry":
            j.update(status="queued", progress=0, message="Waiting")
            QUEUE.append(jid)
            WAKE.set()
        elif action == "remove":
            DB["jobs"] = [x for x in DB["jobs"] if x["id"] != jid]
    save_db()
    return jsonify(ok=True)


def clip_by_id(cid):
    return next((c for c in DB["clips"] if c["id"] == cid), None)


@APP.post("/api/clips/<cid>")
def update_clip(cid):
    body = request.get_json(force=True)
    with LOCK:
        c = clip_by_id(cid)
        if not c:
            return jsonify(error="Not found"), 404
        for k in ("caption", "hook", "status"):
            if k in body:
                c[k] = body[k]
        if "post" in body:
            p = body["post"]
            p["at"] = time.time()
            c["posts"].append(p)
            c["status"] = "posted"
        if "submitted" in body:
            for p in c["posts"]:
                if p.get("url") == body["submitted"] or body["submitted"] == "all":
                    p["submitted"] = time.time()
            if all(p.get("submitted") for p in c["posts"]):
                c["status"] = "submitted"
    save_db()
    return jsonify(ok=True)


@APP.post("/api/clips/<cid>/rerender")
def rerender(cid):
    body = request.get_json(force=True)
    c = clip_by_id(cid)
    if not c:
        return jsonify(error="Not found"), 404
    start, end = float(body.get("start", c["start"])), float(body.get("end", c["end"]))
    if end - start < 3:
        return jsonify(error="Clip must be at least 3 seconds."), 400
    hook = body.get("hook", c["hook"])
    if DB["settings"].get("clean_language", True) and P.has_swear(hook):
        return jsonify(error="That hook has swearing in it. Change it and try again."), 400
    try:
        render_again(c, start, end, hook, body.get("layout"))
    except FileNotFoundError as e:
        return jsonify(error=str(e)), 400
    except Exception as e:  # noqa: BLE001
        return jsonify(error=str(e)[:300]), 500
    with LOCK:
        c.pop("needs_recut", None)
        c.pop("swear_note", None)
    save_db()
    return jsonify(ok=True)


@APP.delete("/api/clips/<cid>")
def delete_clip(cid):
    with LOCK:
        c = clip_by_id(cid)
        if c:
            for f in (clip_path(c), thumb_path(c)):
                try:
                    f.unlink()
                except OSError:
                    pass
            DB["clips"] = [x for x in DB["clips"] if x["id"] != cid]
    save_db()
    return jsonify(ok=True)


@APP.post("/api/open")
def open_folder():
    body = request.get_json(silent=True) or {}
    target = P.CLIP_DIR
    if body.get("campaign"):
        target = P.CLIP_DIR / campaign_folder_name(body["campaign"])
        target.mkdir(parents=True, exist_ok=True)
    if body.get("file"):
        cand = (P.CLIP_DIR / body["file"]).resolve()
        if P.CLIP_DIR.resolve() in cand.parents:
            target = cand
    try:
        if os.name == "nt":
            if target.is_file():
                subprocess.Popen(["explorer", "/select,", str(target)])
            else:
                os.startfile(str(target))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R" if target.is_file() else "", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target.parent if target.is_file() else target)])
    except Exception as e:  # noqa: BLE001
        return jsonify(error=str(e)), 500
    return jsonify(ok=True)


@APP.post("/api/cleanup")
def cleanup():
    """Delete downloaded source videos to free disk space (clips are kept)."""
    freed = 0
    for f in P.DL_DIR.glob("*"):
        try:
            freed += f.stat().st_size
            f.unlink()
        except OSError:
            pass
    for f in P.WORK_DIR.glob("*.wav"):
        try:
            freed += f.stat().st_size
            f.unlink()
        except OSError:
            pass
    return jsonify(ok=True, freed_mb=round(freed / 1e6))


# ---------------------------------------------------------------- account setup helpers
_NAME_FILLER = {"clips", "clip", "clipping", "twitch", "kick", "youtube", "yt", "tiktok", "stream", "streams", "streamer",
                "highlights", "highlight", "campaign", "campaigns", "official", "the", "daily", "moments", "shorts",
                "reels", "best", "of", "podcast", "vods", "vod", "live", "fan", "page", "new"}


def _name_core(name: str) -> str:
    """The creator's name inside a campaign name: "Irubyana Twitch Clips" -> "Irubyana",
    "Card Breaks with Emma Roberts" -> "Emma Roberts"."""
    m = re.split(r"\s+(?:with|by|ft\.?|feat\.?|featuring)\s+", name or "", maxsplit=1, flags=re.I)
    if len(m) == 2 and m[1].strip():
        name = m[1]
    words = re.findall(r"[A-Za-z0-9']+", name or "")
    core = [w for w in words if w.lower() not in _NAME_FILLER]
    return " ".join(core or words) or "Creator"


def _slug_fit(words, limit=16) -> str:
    """Joins words into a handle part of at most `limit` characters, dropping whole words, not cutting them."""
    out = ""
    for w in (re.sub(r"[^a-z0-9]", "", x.lower()) for x in words):
        if w and len(out) + len(w) <= limit:
            out += w
    return out or re.sub(r"[^a-z0-9]", "", "".join(words).lower())[:limit]


def _campaign_names(camp: dict) -> dict:
    """Display names, handles and bio for the clip accounts, always from the campaign's current name
    (a campaign renamed after it was made keeps no trace of its old name)."""
    name = camp.get("name") or "Creator"
    core = _name_core(name)
    words = core.split()
    base = _slug_fit(words) or "clips"
    first = _slug_fit(words[:1])
    show = re.split(r"\s+(?:with|by|ft\.?|feat\.?|featuring)\s+", name, maxsplit=1, flags=re.I)
    show_base = _slug_fit([w for w in show[0].split() if w.lower() not in _NAME_FILLER]) if len(show) == 2 else ""
    niche = camp.get("niche") or "Best moments, quotes and funny clips"
    handles = [f"{base}clips", f"{base}clipsdaily", f"{base}.clips", f"{base}moments", f"daily{base}clips",
               f"{base}highlights", f"{base}daily", f"best.of.{base}", f"{base}reels", f"{base}_vault",
               f"{base}clipped", f"its{base}clips"]
    extra = [h for h in (f"{first}clips" if first and first != base else "", f"{show_base}clips" if show_base else "",
                         f"{show_base}.{first}" if show_base and first else "") if h]
    handles[2:2] = extra
    handles = list(dict.fromkeys(h[:30] for h in handles))[:12]
    displays = [f"{core} Clips", f"{core} Clips Daily", f"{core} Moments", f"Best of {core}", f"{core} Highlights", f"Daily {core}"]
    if len(show) == 2:
        displays.insert(1, show[0].strip() + " Clips")
    displays = list(dict.fromkeys(displays))[:7]
    bio = f"Daily clips of {core}. {niche}. Fan page, not affiliated."
    yt_desc = (f"The best moments from {core}, clipped daily. {niche}.\n\n"
               f"This is a fan clip channel and isn't run by {core}. New Shorts every day.")
    return {"handles": handles, "displays": displays, "bio": bio, "youtube_description": yt_desc}


def _http_status(url: str) -> tuple[int, str]:
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, headers={"user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128 Safari/537.36",
                                               "accept-language": "en-US,en;q=0.9", "cookie": "CONSENT=YES+cb; SOCS=CAI"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read(400000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:  # noqa: BLE001
        return 0, ""


def _check_handle(h: str) -> dict:
    out = {}
    code, _ = _http_status(f"https://www.youtube.com/@{h}")
    out["youtube"] = "free" if code == 404 else "taken" if code == 200 else "unknown"
    code, html = _http_status(f"https://www.tiktok.com/@{h}")
    if code == 404 or "Couldn't find this account" in html or '"statusCode":10221' in html or '"statusCode":10202' in html:
        out["tiktok"] = "free"
    elif code == 200 and f'"uniqueId":"{h}"' in html:
        out["tiktok"] = "taken"
    else:
        out["tiktok"] = "unknown"
    out["instagram"] = "unknown"
    return out


@APP.get("/api/accounts")
def accounts():
    camp = campaign_by_id(request.args.get("campaign") or (DB.get("campaign") or campaigns()[0]["id"]))
    acc = DB.setdefault("accounts", {}).get(camp["id"], {})
    return jsonify({**_campaign_names(camp), "saved": acc})


@APP.post("/api/accounts/check")
def accounts_check():
    from concurrent.futures import ThreadPoolExecutor
    hs = [re.sub(r"[^a-z0-9._]", "", h.lower())[:30] for h in (request.get_json(force=True).get("handles") or [])][:12]
    with ThreadPoolExecutor(6) as ex:
        res = dict(zip(hs, ex.map(_check_handle, hs)))
    return jsonify(res)


@APP.get("/api/links")
def links_get():
    """Per campaign: the TikTok and X accounts (handles) saved by hand. Synced like the rest of Accounts."""
    accs = DB.get("accounts", {})
    return jsonify({c["id"]: (accs.get(c["id"]) or {}).get("links", {}) for c in campaigns()})


@APP.post("/api/links")
def links_set():
    b = request.get_json(force=True) or {}
    plat = b.get("platform")
    if "client_email" in b:  # the client's own email, used when making their accounts (Create accounts)
        ce = (b.get("client_email") or "").strip()[:120]
        if ce and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", ce):
            return jsonify(error="That doesn't look like an email address."), 400
        with LOCK:
            links = DB.setdefault("accounts", {}).setdefault(campaign_by_id(b.get("campaign"))["id"], {}).setdefault("links", {})
            if ce:
                links["client_email"] = ce
            else:
                links.pop("client_email", None)
        save_db()
        if not plat:
            return jsonify(ok=True)
    if plat not in ("tiktok", "x", "instagram", "facebook", "youtube"):
        return jsonify(error="Unknown platform"), 400
    if "email" in b:  # the email of the account on that platform, typed by hand (TikTok and X have no sign-in here)
        em = (b.get("email") or "").strip()[:120]
        if em and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", em):
            return jsonify(error="That doesn't look like an email address."), 400
        with LOCK:
            links = DB.setdefault("accounts", {}).setdefault(campaign_by_id(b.get("campaign"))["id"], {}).setdefault("links", {})
            if em:
                links[plat + "_email"] = em
            else:
                links.pop(plat + "_email", None)
        save_db()
        if "handle" not in b:
            return jsonify(ok=True)
    h = re.sub(r"^https?://(www\.)?(tiktok\.com/|x\.com/|twitter\.com/|instagram\.com/|facebook\.com/|youtube\.com/)", "", (b.get("handle") or "").strip())
    h = re.sub(r"[/?#].*$", "", h).lstrip("@")[:60]
    with LOCK:
        acc = DB.setdefault("accounts", {}).setdefault(campaign_by_id(b.get("campaign"))["id"], {})
        links = acc.setdefault("links", {})
        if h:
            links[plat] = h
        else:
            links.pop(plat, None)
    save_db()
    return jsonify(ok=True, handle=h)


@APP.post("/api/accounts/save")
def accounts_save():
    body = request.get_json(force=True)
    with LOCK:
        DB.setdefault("accounts", {})[body["campaign"]] = body.get("data", {})
    save_db()
    return jsonify(ok=True)


# ---------------------------------------------------------------- YouTube upload
@APP.get("/api/youtube")
def yt_status():
    cid = request.args.get("campaign") or None
    try:
        out = YT.status(cid)
    except Exception as e:  # noqa: BLE001
        out = {"has_secret": YT.SECRET.exists(), "connected": False, "error": str(e)[:200]}
    out["campaigns"] = [{"id": c["id"], "name": c["name"], **v} for c in campaigns()
                        for v in [YT.overview([c["id"]])[c["id"]]]]
    return jsonify(out)


@APP.post("/api/youtube/secret")
def yt_secret():
    try:
        YT.save_secret(request.get_json(force=True).get("text", ""))
        share_keys()
    except ValueError as e:
        return jsonify(error=str(e)), 400
    return jsonify(ok=True)


@APP.post("/api/youtube/connect")
def yt_connect():
    body = request.get_json(force=True) or {}
    try:
        url = YT.start_connect(body.get("campaign") if body.get("own") else None, RUN_PORT)
    except Exception as e:  # noqa: BLE001
        return jsonify(error=str(e)), 400
    return jsonify(ok=True, url=url)


OAUTH_PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Clip Engine</title>
<body style="font:17px/1.6 system-ui;max-width:560px;margin:60px auto;padding:0 16px">{}</body>"""


@APP.get("/oauth/google")
def google_callback():
    if request.args.get("error"):
        return OAUTH_PAGE.format(f"<h2>Not connected</h2><p>Google said: {html.escape(request.args['error'])}. Close this tab and press Connect again.</p>")
    try:
        key = YT.finish(request.args.get("code", ""), request.args.get("state", ""))
    except Exception as e:  # noqa: BLE001
        return OAUTH_PAGE.format(f"<h2>Not connected</h2><p>{html.escape(str(e))}</p>")
    who = (("Spare channel (Trickster profile " + key[5:] + ")") if str(key).startswith("pool-")
           else campaign_by_id(key)["name"]) if key else "The default channel"
    return OAUTH_PAGE.format(f"<h2>Connected</h2><p><b>{html.escape(who)}</b> can now upload to YouTube. You can close this tab.</p>")


@APP.post("/api/oauth/finish")
def oauth_finish():
    """A sign-in done on another laptop or phone: the address of the page it ended on (which didn't load there)."""
    url = ((request.get_json(force=True) or {}).get("url") or "").strip()
    try:
        if "/oauth/google" in url:
            key = YT.finish_from_url(url)
            return jsonify(ok=True, platform="YouTube", campaign=campaign_by_id(key)["name"] if key else "default channel")
        if "/oauth/meta" in url or "oauth/meta.html" in url:
            from urllib.parse import parse_qs, urlparse
            q = parse_qs(urlparse(url).query)
            if q.get("error"):
                raise RuntimeError(q.get("error_description", q["error"])[0])
            stt = q.get("state", [""])[0]
            if TT.owns_state(stt):
                cid = TT.finish_login(q.get("code", [""])[0], stt)
                return jsonify(ok=True, platform="TikTok", campaign=campaign_by_id(cid)["name"])
            cid = META.finish_login(q.get("code", [""])[0], stt)
            return jsonify(ok=True, platform="Facebook & Instagram", campaign=campaign_by_id(cid)["name"])
    except Exception as e:  # noqa: BLE001
        return jsonify(error=str(e)[:300]), 400
    return jsonify(error="That isn't a sign-in address from Clip Engine. Copy the whole address from the page the sign-in ended on."), 400


@APP.post("/api/youtube/disconnect")
def yt_disconnect():
    body = request.get_json(force=True) or {}
    YT.disconnect(body.get("campaign") if body.get("own") else None)
    return jsonify(ok=True)


@APP.post("/api/youtube/brand")
def yt_brand():
    body = request.get_json(force=True) or {}
    camp = campaign_by_id(body.get("campaign"))
    banner = None
    if body.get("banner"):
        banner = KIT.KIT_DIR / camp["id"] / Path(body["banner"]).name
        if not banner.exists():
            return jsonify(error="That banner file is gone. Make a new set."), 400
    try:
        r = YT.apply_branding(banner, body.get("description"), body.get("keywords"), camp["id"])
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        return jsonify(error=str(e)[:300]), 400
    return jsonify(ok=True, **r)


@APP.get("/api/youtube/channel")
def yt_channel_info():
    camp = campaign_by_id(request.args.get("campaign"))
    if not YT.has_own(camp["id"]):
        return jsonify(error="This campaign has no YouTube channel connected."), 400
    try:
        return jsonify(YT.channel_info(camp["id"]))
    except Exception as e:  # noqa: BLE001
        return jsonify(error=str(e)[:300]), 400


@APP.post("/api/youtube/refresh")
def yt_refresh():
    camp = campaign_by_id((request.get_json(force=True) or {}).get("campaign"))
    st = YT.refresh(camp["id"])
    return jsonify(ok=True, channel=st.get("channel"), error=st.get("error"))


@APP.post("/api/youtube/move")
def yt_move():
    """Moves a campaign's connected channel to another campaign (e.g. a new month's campaign). If that campaign
    already had a channel, the two swap."""
    b = request.get_json(force=True) or {}
    src, dst = campaign_by_id(b.get("from")), campaign_by_id(b.get("to"))
    if src["id"] != b.get("from") or dst["id"] != b.get("to") or src["id"] == dst["id"]:
        return jsonify(error="Pick another campaign."), 400
    if not YT.has_own(src["id"]):
        return jsonify(error="This campaign has no channel to move."), 400
    swapped = YT.has_own(dst["id"])
    if swapped:
        YT.move(dst["id"], "__swap__")
    YT.move(src["id"], dst["id"])
    if swapped:
        YT.move("__swap__", src["id"])
    return jsonify(ok=True, swapped=swapped)


@APP.post("/api/clips/<cid>/youtube")
def yt_upload(cid):
    c = clip_by_id(cid)
    if not c:
        return jsonify(error="Not found"), 404
    if (c.get("yt_upload") or {}).get("state") == "uploading":
        return jsonify(error="Already uploading"), 400
    body = request.get_json(force=True) or {}
    privacy = body.get("privacy") or DB["settings"].get("youtube_privacy", "public")
    camp = campaign_by_id(c["campaign"])
    tags = list(dict.fromkeys([*camp.get("hashtags", []), *camp.get("extra_tags", [])]))
    title = yt_title(c, camp)
    c["yt_title"] = title
    c["yt_upload"] = {"state": "uploading", "progress": 0}

    def run():
        try:
            r = YT.upload(clip_path(c), title, post_text(c, camp, "youtube"), tags, privacy,
                          lambda f: c["yt_upload"].update(progress=round(f, 3)), campaign=c["campaign"])
            with LOCK:
                c["yt_upload"] = {"state": "done", "progress": 1, **r}
                if r["privacy"] == "public" or privacy != "public":
                    c["posts"].append({"platform": "YouTube Shorts", "url": r["url"], "at": time.time(), "auto": True})
                    if r["privacy"] == "public":
                        c["status"] = "posted"
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            if "youtubeSignupRequired" in msg:
                msg = ("This campaign's Google account has no YouTube channel yet. Sign in to youtube.com with that account, "
                       "press your profile picture > Create a channel, then try again.")
            elif "quotaExceeded" in msg:
                msg = "YouTube's daily upload limit for your Google project is used up. It resets at midnight US Pacific time."
            elif "uploadLimitExceeded" in msg:
                msg = "This YouTube channel has hit its daily upload limit. Try again tomorrow."
            c["yt_upload"] = {"state": "error", "error": msg[:300]}
        save_db()

    threading.Thread(target=run, daemon=True).start()
    save_db()
    return jsonify(ok=True)


# ---------------------------------------------------------------- deleting videos from a campaign's YouTube channel
YT_DELETES: dict = {}  # campaign key -> {state, total, done, failed, error, channel}


@APP.get("/api/youtube/videos")
def yt_videos():
    cid = request.args.get("campaign") or None
    try:
        r = YT.list_videos(cid)
    except Exception as e:  # noqa: BLE001
        return jsonify(error=str(e)[:300]), 400
    mine = {(c.get("yt_upload") or {}).get("id") for c in DB["clips"]} - {None}
    for v in r["videos"]:
        v["clip_engine"] = v["id"] in mine
    return jsonify(**r, job=YT_DELETES.get(cid or "__main__"))


@APP.get("/api/youtube/delete")
def yt_delete_status():
    return jsonify(job=YT_DELETES.get(request.args.get("campaign") or "__main__"))


@APP.post("/api/youtube/delete")
def yt_delete():
    """Permanently deletes the chosen videos. The request must repeat the channel's exact name, typed by the user."""
    b = request.get_json(force=True) or {}
    cid = b.get("campaign") or None
    key = cid or "__main__"
    if b.get("stop"):
        if key in YT_DELETES:
            YT_DELETES[key]["stop"] = True
        return jsonify(ok=True)
    ids = [i for i in (b.get("ids") or []) if isinstance(i, str) and re.fullmatch(r"[\w-]{6,20}", i)]
    if not ids:
        return jsonify(error="Tick the videos to delete first."), 400
    if (YT_DELETES.get(key) or {}).get("state") == "running":
        return jsonify(error="Already deleting on this channel."), 400
    try:
        channel = YT.list_videos(cid, limit=1)["channel"]
    except Exception as e:  # noqa: BLE001
        return jsonify(error=str(e)[:300]), 400
    if (b.get("confirm") or "").strip() != channel.strip():
        return jsonify(error=f"Type the channel name exactly ({channel}) to confirm."), 400
    job = {"state": "running", "total": len(ids), "done": 0, "failed": 0, "error": "", "channel": channel, "stop": False}
    YT_DELETES[key] = job

    def run():
        gone = set()
        for vid in ids:
            if job["stop"]:
                job["error"] = f"Stopped. {len(ids) - job['done'] - job['failed']} not deleted."
                break
            try:
                YT.delete_video(cid, vid)
                job["done"] += 1
                gone.add(vid)
            except Exception as e:  # noqa: BLE001
                msg = str(e)
                if "quotaExceeded" in msg or "dailyLimitExceeded" in msg:
                    job["error"] = (f"YouTube's daily limit reached after {job['done']} deletions. The rest "
                                    f"({len(ids) - job['done'] - job['failed']}) can be deleted tomorrow: open the list again then.")
                    break
                if "videoNotFound" in msg or "404" in msg:
                    job["done"] += 1
                    gone.add(vid)
                    continue
                job["failed"] += 1
                job["error"] = f"Some couldn't be deleted: {msg[:160]}"
            time.sleep(0.2)
        with LOCK:
            for c in DB["clips"]:
                yu = c.get("yt_upload") or {}
                if yu.get("id") in gone:
                    c["yt_upload"] = {"state": "deleted", "id": yu.get("id")}
        save_db()
        job["state"] = "done"

    threading.Thread(target=run, daemon=True).start()
    return jsonify(ok=True, job=job)


# ---------------------------------------------------------------- Trickster: open a campaign's account in its client's profile
TRICK_PLATFORMS = ("tiktok", "instagram", "youtube", "x", "facebook")


def trickster_profile(cid: str, platform: str | None = None) -> str:
    t = ((DB.get("accounts", {}).get(cid) or {}).get("trickster") or {})
    return str((platform and t.get(platform)) or t.get("default") or "").strip()


T3_PREFIX = "t3:"  # a profile reference starting with this is a Trickster 3 profile ID; anything else is Trickster 2


def is_t3(ref) -> bool:
    return str(ref or "").strip().lower().startswith(T3_PREFIX)


def trickster_call(action: str, body: dict, timeout: int = 90, target: str | None = None) -> dict:
    """Calls Trickster 2, or Trickster 3 when target is "t3" or the body's profile_id is a "t3:" reference.
    Both answer the same /api/v2/<action> requests."""
    import urllib.error
    import urllib.request
    st = DB["settings"]
    body = dict(body)
    if target is None and is_t3(body.get("profile_id")):
        target = "t3"
    if target == "t3":
        if is_t3(body.get("profile_id")):
            body["profile_id"] = str(body["profile_id"]).strip()[len(T3_PREFIX):]
        port, token, app_name = int(st.get("trickster3_port") or 8765), st.get("trickster3_token") or "", "Trickster 3"
    else:
        port, token, app_name = int(st.get("trickster_port") or 53200), st.get("trickster_token") or "", "Trickster"
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/v2/{action}", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        return _trickster_send(req, timeout, port, app_name)
    except RuntimeError as e:
        if app_name == "Trickster 3":
            msg = str(e).replace("Trickster isn't answering", "Trickster 3 isn't answering").replace(
                "Open Trickster on this laptop and turn on its API (API panel)", "Open Trickster 3 and press Automation API").replace(
                "Trickster refused the token. In Trickster open the API panel, press Copy token, and paste it in Clip Engine "
                "(Settings > Accounts per campaign > Trickster).",
                "Trickster 3 refused the token. In Trickster 3 press Automation API (it copies the token) and paste it in "
                "Clip Engine (Settings > Trickster 3).").replace("Trickster: ", "Trickster 3: ")
            raise RuntimeError(msg) from None
        raise


def _trickster_send(req, timeout, port, app_name) -> dict:
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            data = json.loads(e.read() or b"{}")
        except Exception:  # noqa: BLE001
            data = {}
        if e.code in (401, 403):
            raise RuntimeError("Trickster refused the token. In Trickster open the API panel, press Copy token, and paste it in "
                               "Clip Engine (Settings > Accounts per campaign > Trickster).") from None
        if not data:
            raise RuntimeError(f"Trickster answered {e.code}.") from None
    except (urllib.error.URLError, OSError):
        raise RuntimeError(f"Trickster isn't answering on port {port}. Open Trickster on this laptop and turn on its API "
                           "(API panel), then try again.") from None
    err = (data.get("error") or {}) if isinstance(data, dict) else {}
    if isinstance(err, str):  # an app without the /api/v2 routes (e.g. an old Trickster 3)
        raise RuntimeError("Trickster: Unknown endpoint" if "not found" in err.lower() else f"Trickster: {err}")
    if err.get("code") not in (0, None):
        raise RuntimeError(f"Trickster: {err.get('message') or 'error'}")
    return data.get("data") or {}


@APP.get("/api/trickster")
def trickster_get():
    st = DB["settings"]
    accs = DB.get("accounts", {})
    return jsonify(port=int(st.get("trickster_port") or 53200), has_token=bool(st.get("trickster_token")),
                   t3_port=int(st.get("trickster3_port") or 8765), has_t3_token=bool(st.get("trickster3_token")),
                   profiles={c["id"]: (accs.get(c["id"]) or {}).get("trickster", {}) for c in campaigns()})


@APP.get("/api/trickster/profiles")
def trickster_profiles():
    """Every profile in Trickster 2 and Trickster 3, for the profile pickers. Each app that isn't
    running (or has no token saved) is just left out, with a note."""
    st = DB["settings"]
    out, notes = [], []
    for target, label, has in ((None, "Trickster 2", st.get("trickster_token")), ("t3", "Trickster 3", st.get("trickster3_token"))):
        if not has:
            continue
        try:
            rows, page = [], 1
            while True:
                got = trickster_call("profile-list", {"page": page, "limit": 1000}, timeout=20, target=target)
                batch = got.get("list") or []
                rows += batch
                if not batch or len(rows) >= int(got.get("total") or 0) or page >= 20 or target == "t3":
                    break
                page += 1
        except Exception as e:  # noqa: BLE001
            notes.append(str(e)[:200])
            continue
        for d in rows:
            if target == "t3":
                ref = T3_PREFIX + str(d.get("profile_id") or "")
            else:
                ref = str(d.get("no") or d.get("profile_id") or "")
            if not ref or ref == T3_PREFIX:
                continue
            bits = [str(d.get("name") or d.get("profile_id") or "")]
            if d.get("client"):
                bits.append(str(d["client"]))
            bits.append(label)
            out.append({"ref": ref, "label": " · ".join(b for b in bits if b), "app": label})
    return jsonify(profiles=out, notes=notes)


@APP.post("/api/trickster/settings")
def trickster_settings():
    b = request.get_json(force=True) or {}
    t3 = b.get("app") == "t3"
    key = "trickster3_" if t3 else "trickster_"
    with LOCK:
        if "token" in b:
            DB["settings"][key + "token"] = str(b["token"]).strip()
        if b.get("port"):
            DB["settings"][key + "port"] = int(b["port"])
    save_db()
    try:
        info = trickster_call("ping", {}, timeout=8, target="t3" if t3 else None)
        return jsonify(ok=True, message=f"Connected to {'Trickster 3' if t3 else 'Trickster'} ({info.get('profiles', '?')} profiles)."
                       + (" Its profiles show in the Account pool; type t3: before a Trickster 3 profile ID to link one by hand." if t3 else ""))
    except Exception as e:  # noqa: BLE001
        return jsonify(ok=False, message=str(e))


@APP.post("/api/trickster/link")
def trickster_link():
    b = request.get_json(force=True) or {}
    plat = b.get("platform") or "default"
    if plat not in TRICK_PLATFORMS + ("default",):
        return jsonify(error="Unknown platform"), 400
    prof = re.sub(r"[^\w .:-]", "", str(b.get("profile") or "")).strip()[:60]
    with LOCK:
        t = DB.setdefault("accounts", {}).setdefault(campaign_by_id(b.get("campaign"))["id"], {}).setdefault("trickster", {})
        if prof:
            t[plat] = prof
        else:
            t.pop(plat, None)
    save_db()
    return jsonify(ok=True)


@APP.post("/api/trickster/open")
def trickster_open():
    b = request.get_json(force=True) or {}
    cid = campaign_by_id(b.get("campaign"))["id"]
    prof = trickster_profile(cid, b.get("platform"))
    if not prof:
        return jsonify(error="No Trickster profile linked to this campaign yet (Settings > Accounts per campaign)."), 400
    url = str(b.get("url") or "")
    if url and not re.match(r"^https://", url):
        url = ""
    try:
        d = trickster_call("profile-open", {"profile_id": prof, **({"url": url} if url else {})})
    except Exception as e:  # noqa: BLE001
        return jsonify(error=str(e)[:300]), 400
    return jsonify(ok=True, profile=d.get("profile_id", prof), no=d.get("no"))


@APP.get("/api/trickster/accounts")
def trickster_accounts():
    """The account pool: every Trickster profile and which platforms it is signed into, plus which
    campaign (if any) already uses it for each platform."""
    st = DB["settings"]
    lists, notes = [], []
    for target, label, has in ((None, "Trickster", st.get("trickster_token")), ("t3", "Trickster 3", st.get("trickster3_token"))):
        if not has:
            continue
        try:
            got = trickster_call("profile-logins", {}, timeout=900, target=target)
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            if "Unknown endpoint" in msg:
                msg = f"Your {label} is too old to list sign-ins. Update {label} (it updates itself on restart), then scan again."
            notes.append(msg[:300])
            continue
        for d in got.get("list") or []:
            if target == "t3":
                d = dict(d, no=T3_PREFIX + str(d.get("profile_id") or d.get("no")), app="Trickster 3")
            lists.append(d)
        if got.get("cloud_error"):
            notes.append(got["cloud_error"])
        data_cloud = got.get("cloud_checked")
        if data_cloud:
            notes.append(f"{data_cloud} {label} profiles with logins saved in its cloud.")
    if not lists and notes:
        return jsonify(error=" ".join(notes)[:400]), 400
    if not st.get("trickster_token") and not st.get("trickster3_token"):
        return jsonify(error="Connect Trickster or Trickster 3 first (their boxes below)."), 400
    data = {"list": lists}
    accs = DB.get("accounts", {})
    uses = []  # (campaign id, campaign name, platform or "default", profile ref)
    for c in campaigns():
        for plat, ref in ((accs.get(c["id"]) or {}).get("trickster") or {}).items():
            if ref:
                uses.append((c["id"], c["name"], plat, str(ref).strip().lower()))
    out = []
    for d in data.get("list") or []:
        if d.get("app") == "Trickster 3":
            keys = {str(d.get("no")).lower()}
        else:
            keys = {str(d.get("no") or "").lower(), str(d.get("profile_id") or "").lower(), str(d.get("name") or "").lower()} - {""}
        used = {}
        for plat in TRICK_PLATFORMS:
            # a platform-specific link wins over the campaign's general ("default") one, as in trickster_profile()
            for cid, cname, lp, ref in uses:
                if ref in keys and (lp == plat or (lp == "default" and plat not in
                                    ((accs.get(cid) or {}).get("trickster") or {}))):
                    used[plat] = {"campaign": cid, "name": cname, "via_default": lp == "default"}
                    break
        out.append({"no": d.get("no"), "profile_id": d.get("profile_id"), "group": d.get("group"), "name": d.get("name"),
                    "app": d.get("app") or "Trickster",
                    "client": d.get("client"), "account": d.get("account"), "is_open": d.get("is_open"),
                    "logins": d.get("logins") or {}, "used": used, "cloud_only": d.get("cloud_only") or []})
    pool = YT.pool_list()
    for x in out:
        x["yt_spare"] = pool.get(YT.pool_key(x["no"])[5:]) or (
            None if x["app"] == "Trickster 3" else pool.get(YT.pool_key(x["profile_id"] or "")[5:]))
    return jsonify(profiles=out, note=" ".join(notes)[:500])


@APP.get("/api/pool/youtube")
def pool_youtube():
    return jsonify(YT.pool_list())


@APP.post("/api/pool/youtube/connect")
def pool_youtube_connect():
    """Starts connecting a spare channel (a Trickster profile no campaign uses yet) and opens the sign-in in it."""
    prof = re.sub(r"[^\w .:-]", "", str((request.get_json(force=True) or {}).get("profile") or "")).strip()[:60]
    if not prof:
        return jsonify(error="Which Trickster profile?"), 400
    try:
        url = YT.start_connect(YT.pool_key(prof), RUN_PORT)
    except Exception as e:  # noqa: BLE001
        return jsonify(error=str(e)), 400
    try:
        trickster_call("profile-open", {"profile_id": prof, "url": url})
        opened = True
    except Exception:  # noqa: BLE001
        opened = False
    return jsonify(ok=True, url=url, opened=opened)


@APP.post("/api/pool/open")
def pool_open():
    """Opens a Trickster profile (no campaign needed) at a page."""
    b = request.get_json(force=True) or {}
    prof = re.sub(r"[^\w .:-]", "", str(b.get("profile") or "")).strip()[:60]
    try:
        trickster_call("profile-open", {"profile_id": prof, "url": str(b.get("url") or "")[:500]})
    except Exception as e:  # noqa: BLE001
        return jsonify(error=str(e)[:300]), 400
    return jsonify(ok=True)


@APP.post("/api/pool/youtube/recheck")
def pool_youtube_recheck():
    """Asks YouTube again which channel a connected spare has (e.g. after making one)."""
    prof = re.sub(r"[^\w .:-]", "", str((request.get_json(force=True) or {}).get("profile") or "")).strip()[:60]
    st = YT.status(YT.pool_key(prof))
    return jsonify(ok=True, channel=st.get("channel"), no_channel=st.get("no_channel"), error=st.get("error"))


@APP.post("/api/pool/youtube/close")
def pool_youtube_close():
    prof = str((request.get_json(force=True) or {}).get("profile") or "").strip()
    try:
        trickster_call("profile-close", {"profile_id": prof}, timeout=30)
    except Exception:  # noqa: BLE001
        pass
    return jsonify(ok=True)


@APP.post("/api/pool/assign")
def pool_assign():
    """Gives a Trickster profile to a campaign for one platform. For YouTube, its connected channel moves too:
    from the spare pool, or from the campaign that had it (from_campaign). A channel the campaign already had
    goes back to the spare pool under its own profile."""
    b = request.get_json(force=True) or {}
    plat, prof = b.get("platform"), re.sub(r"[^\w .:-]", "", str(b.get("profile") or "")).strip()[:60]
    if plat not in TRICK_PLATFORMS or not prof:
        return jsonify(error="Unknown platform or profile"), 400
    cid = campaign_by_id(b.get("campaign"))["id"]
    if cid != b.get("campaign"):
        return jsonify(error="That campaign doesn't exist"), 400
    moved = False
    if plat == "youtube":
        src = YT.pool_key(prof) if YT.has_own(YT.pool_key(prof)) else None
        frm = b.get("from_campaign")
        if not src and frm and frm != cid and YT.has_own(frm) and trickster_profile(frm, "youtube") == prof:
            src = frm
        if src:
            if YT.has_own(cid):  # the campaign's current channel goes back to the spares
                old = trickster_profile(cid, "youtube")
                if not old or old == prof:
                    return jsonify(error="This campaign already has a connected YouTube channel and no Trickster "
                                         "profile to park it under. Disconnect it first."), 409
                YT.move(cid, YT.pool_key(old))
            YT.move(src, cid)
            moved = True
    with LOCK:
        accs = DB.setdefault("accounts", {})
        accs.setdefault(cid, {}).setdefault("trickster", {})[plat] = prof
        frm = b.get("from_campaign")
        if frm and frm != cid and ((accs.get(frm) or {}).get("trickster") or {}).get(plat) == prof:
            accs[frm]["trickster"].pop(plat, None)
    save_db()
    return jsonify(ok=True, moved_channel=moved)


@APP.post("/api/trickster/close")
def trickster_close():
    """Closes the campaign's profile for that platform (used by Connect all, so 200 clients don't stay open)."""
    b = request.get_json(force=True) or {}
    prof = trickster_profile(campaign_by_id(b.get("campaign"))["id"], b.get("platform"))
    if not prof:
        return jsonify(ok=True)
    try:
        trickster_call("profile-close", {"profile_id": prof}, timeout=30)
    except Exception as e:  # noqa: BLE001
        return jsonify(ok=False, error=str(e)[:200])
    return jsonify(ok=True)


@APP.post("/api/trickster/import")
def trickster_import():
    """A CSV or Excel sheet linking campaigns (by campaign name, or by the client email connected to the campaign)
    to Trickster profiles. Headers are matched loosely: campaign/client, email, platform, trickster/profile."""
    name = request.args.get("name") or "sheet.csv"
    raw = request.get_data()
    rows = []
    try:
        if name.lower().endswith((".xlsx", ".xlsm")):
            import io
            import openpyxl
            ws = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True).active
            rows = [[("" if v is None else str(v)).strip() for v in r] for r in ws.iter_rows(values_only=True)]
        else:
            import csv
            import io
            text = raw.decode("utf-8-sig", "replace")
            dialect = csv.Sniffer().sniff(text[:2000], delimiters=",\t;") if text.strip() else csv.excel
            rows = [[c.strip() for c in r] for r in csv.reader(io.StringIO(text), dialect)]
    except Exception as e:  # noqa: BLE001
        return jsonify(error=f"Couldn't read that sheet: {str(e)[:150]}"), 400
    rows = [r for r in rows if any(r)]
    if len(rows) < 2:
        return jsonify(error="The sheet needs a header row and at least one row of links."), 400
    head = [h.lower() for h in rows[0]]

    def col(*words):
        for i, h in enumerate(head):
            if any(w in h for w in words):
                return i
        return None
    create = request.args.get("create") == "1"
    # Per-platform profile columns ("YouTube profile", "Instagram", "TikTok Trickster" ...) win over the general one
    plat_cols = {}
    for i, h in enumerate(head):
        hp = h.replace("twitter", "x ")
        for p_ in TRICK_PLATFORMS:
            if (p_ == "x" and re.search(r"\bx\b", hp)) or (p_ != "x" and p_ in hp):
                if "email" not in hp and "mail" not in hp and "user" not in hp:
                    plat_cols.setdefault(p_, i)
    c_camp = col("campaign", "client")
    if c_camp is None:
        c_camp = next((i for i, h in enumerate(head) if "name" in h and "user" not in h and i not in plat_cols.values()), None)
    c_mail, c_plat = col("email", "e-mail", "mail"), col("platform")
    c_prof = next((i for i, h in enumerate(head) if any(w in h for w in ("trickster", "profile", "no.", "number"))
                   and i not in plat_cols.values()), None)
    c_tags = col("hashtag", "tags")
    c_src = col("source", "link", "footage", "drive")
    if (c_prof is None and not plat_cols) or (c_camp is None and c_mail is None):
        return jsonify(error="Couldn't find the columns. Use headers like: Client (or Campaign), Trickster profile "
                             "(or one column per platform: YouTube profile, Instagram profile, TikTok profile)."), 400
    camps = campaigns()
    created = []
    if create and c_camp is not None:
        # One campaign per client: make the ones that don't exist yet, as copies of the "Any creator" template
        known = {c["name"].strip().lower() for c in camps}
        ids = {c["id"] for c in camps}
        tmpl = next((c for c in camps if c["id"] == "generic"), None) or {
            "pay": "", "sources": [], "hashtags": [], "extra_tags": [], "keywords": [],
            "look_for_short": "funny, memorable or quotable", "look_for": ["Funny moments", "Strong quotes", "Big reactions"],
            "platforms": ["Instagram Reels", "TikTok", "YouTube Shorts"], "submit_within_min": 0,
            "rules": ["Check the campaign's own rules before posting"], "niche": "Best moments, quotes and funny clips", "join_url": ""}
        for r in rows[1:]:
            nm = (r[c_camp] if c_camp < len(r) else "").strip()[:80]
            if not nm or nm.lower() in known:
                continue
            cid, k = slug(nm, 30), 2
            while cid in ids:
                cid = f"{slug(nm, 26)}-{k}"; k += 1
            nc = json.loads(json.dumps(tmpl))
            nc.update(id=cid, name=nm, sources=[], join_url="", pay="")
            tg = (r[c_tags] if c_tags is not None and c_tags < len(r) else "")
            if tg:
                nc["hashtags"] = ["#" + t.lstrip("#") for t in re.split(r"[\s,;]+", tg) if t.strip("#")][:15]
            sr = (r[c_src] if c_src is not None and c_src < len(r) else "")
            if sr:
                nc["sources"] = [u for u in re.split(r"[\s,;]+", sr) if u.startswith("http")][:20]
            camps.append(nc); known.add(nm.lower()); ids.add(cid); created.append(nm)
        if created:
            write_campaigns_text(json.dumps(camps, indent=2), encoding="utf-8")
            camps = campaigns()
    by_name = {c["name"].strip().lower(): c["id"] for c in camps}
    by_mail = {}
    for c in camps:
        e = (YT._names().get(c["id"]) or {}).get("email")
        if e:
            by_mail[e.lower()] = c["id"]
    done, missed = 0, []
    with LOCK:
        for r in rows[1:]:
            get = lambda i: r[i] if i is not None and i < len(r) else ""  # noqa: E731
            clean = lambda v: re.sub(r"[^\w .:-]", "", v).strip()[:60]  # noqa: E731
            prof = clean(get(c_prof))
            per = {p_: clean(get(i)) for p_, i in plat_cols.items() if clean(get(i))}
            cid = by_name.get(get(c_camp).lower()) or by_mail.get(get(c_mail).lower())
            em = get(c_mail).strip()[:120]
            if cid and em and re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", em):  # kept for Create accounts
                DB.setdefault("accounts", {}).setdefault(cid, {}).setdefault("links", {})["client_email"] = em
            if not prof and not per:
                continue
            if not cid:
                missed.append(get(c_camp) or get(c_mail))
                continue
            t = DB.setdefault("accounts", {}).setdefault(cid, {}).setdefault("trickster", {})
            if prof:
                plat = get(c_plat).lower().replace("twitter", "x")
                plat = next((p for p in TRICK_PLATFORMS if p in plat), "default") if plat else "default"
                t[plat] = prof
            t.update(per)
            done += 1
    save_db()
    return jsonify(ok=True, linked=done, created=len(created), unmatched=missed[:30])


# ---------------------------------------------------------------- Instagram and Facebook (per campaign)
@APP.get("/api/meta")
def meta_status():
    cfg = META.app_config()
    return jsonify(has_app=bool(cfg.get("app_id")), app_id=cfg.get("app_id", ""), relay=META.RELAY,
                   has_ig_app=bool(cfg.get("ig_app_id")), ig_app_id=cfg.get("ig_app_id", ""),
                   campaigns=[{"id": c["id"], "name": c["name"], **META.public_status(c["id"])} for c in campaigns()])


@APP.post("/api/meta/app")
def meta_app():
    b = request.get_json(force=True) or {}
    try:
        if "ig_app_id" in b:
            META.save_ig_app(b.get("ig_app_id", ""), b.get("ig_app_secret", ""))
        else:
            if (b.get("app_id") or "").strip() and (b.get("app_id") or "").strip() == META.app_config().get("ig_app_id"):
                return jsonify(error="That's your Instagram app ID. It goes in the \"Instagram only, no Facebook account "
                                     "needed\" section below, not here."), 400
            META.save_app(b.get("app_id", ""), b.get("app_secret", ""))
    except META.MetaError as e:
        return jsonify(error=str(e)), 400
    share_keys()
    return jsonify(ok=True)


@APP.post("/api/meta/connect")
def meta_connect():
    b = request.get_json(force=True) or {}
    cid = b.get("campaign")
    try:
        fn = META.ig_login_url if b.get("mode") == "ig" else META.login_url
        url = fn(campaign_by_id(cid)["id"], RUN_PORT)
    except META.MetaError as e:
        return jsonify(error=str(e)), 400
    return jsonify(ok=True, url=url)


@APP.get("/oauth/meta")
def meta_callback():
    page = """<!doctype html><meta charset="utf-8"><title>Clip Engine</title><body style="font:17px system-ui;max-width:560px;margin:60px auto;padding:0 16px">{}</body>"""
    if request.args.get("error"):
        msg = request.args.get("error_description") or request.args.get("error")
        return page.format(f"<h2>Not connected</h2><p>{html.escape(msg)}</p><p>Close this tab and press Connect again in Clip Engine.</p>")
    if TT.owns_state(request.args.get("state", "")):
        try:
            cid = TT.finish_login(request.args.get("code", ""), request.args.get("state", ""))
        except Exception as e:  # noqa: BLE001
            return page.format(f"<h2>Not connected</h2><p>{html.escape(str(e))}</p>")
        st = TT.public_status(cid)
        who = f" <b>@{html.escape(st['username'])}</b>" if st.get("username") else ""
        return page.format(f"<h2>Connected</h2><p><b>{html.escape(campaign_by_id(cid)['name'])}</b> now posts to TikTok{who}."
                           "</p><p>You can close this tab.</p>")
    try:
        cid = META.finish_login(request.args.get("code", ""), request.args.get("state", ""))
        st = META.public_status(cid)
    except META.MetaError as e:
        return page.format(f"<h2>Not connected</h2><p>{html.escape(str(e))}</p>")
    name = campaign_by_id(cid)["name"]
    if st["choices"]:
        return page.format(f"<h2>Almost done</h2><p>Signed in for <b>{html.escape(name)}</b>. That account has several Facebook Pages: "
                           "go back to Clip Engine (Settings) and pick which Page this campaign posts to.</p>")
    if st.get("mode") == "ig":
        return page.format(f"<h2>Connected</h2><p><b>{html.escape(name)}</b> now posts Reels to Instagram "
                           f"<b>@{html.escape(st['instagram'])}</b>.</p><p>You can close this tab.</p>")
    ig = f" and Instagram @{html.escape(st['instagram'])}" if st["instagram"] else " (no Instagram account is linked to this Page)"
    return page.format(f"<h2>Connected</h2><p><b>{html.escape(name)}</b> now posts to the Facebook Page "
                       f"<b>{html.escape(st['page'])}</b>{ig}.</p><p>You can close this tab.</p>")


@APP.get("/api/tiktok")
def tiktok_state():
    cfg = TT.app_config()
    return jsonify(has_app=TT.has_app(), client_key=cfg.get("client_key", ""),
                   campaigns=[{"id": c["id"], "name": c["name"], **TT.public_status(c["id"])} for c in campaigns()])


@APP.post("/api/tiktok/app")
def tiktok_app():
    b = request.get_json(force=True) or {}
    try:
        TT.save_app(b.get("client_key", ""), b.get("client_secret", ""))
    except TT.TikTokError as e:
        return jsonify(error=str(e)), 400
    share_keys()
    return jsonify(ok=True)


@APP.post("/api/tiktok/connect")
def tiktok_connect():
    cid = campaign_by_id((request.get_json(force=True) or {}).get("campaign"))["id"]
    try:
        return jsonify(url=TT.login_url(cid, RUN_PORT))
    except TT.TikTokError as e:
        return jsonify(error=str(e)), 400


@APP.post("/api/tiktok/disconnect")
def tiktok_disconnect():
    TT.disconnect(campaign_by_id((request.get_json(force=True) or {}).get("campaign"))["id"])
    return jsonify(ok=True)


@APP.get("/api/tiktok/creator")
def tiktok_creator():
    """What TikTok allows for this account right now: shown in the post box (TikTok's posting rules require it)."""
    try:
        return jsonify(TT.creator_info(campaign_by_id(request.args.get("campaign"))["id"]))
    except TT.TikTokError as e:
        return jsonify(error=str(e)), 400


@APP.post("/api/meta/choose")
def meta_choose():
    b = request.get_json(force=True) or {}
    try:
        META.choose_page(b.get("campaign", ""), b.get("page_id", ""))
    except META.MetaError as e:
        return jsonify(error=str(e)), 400
    return jsonify(ok=True)


@APP.post("/api/meta/disconnect")
def meta_disconnect():
    META.disconnect((request.get_json(force=True) or {}).get("campaign", ""))
    return jsonify(ok=True)


@APP.post("/api/clips/<cid>/social")
def social_post(cid):
    """Posts a clip to Instagram Reels or a Facebook Page as Reels, from the campaign's own account."""
    c = clip_by_id(cid)
    if not c:
        return jsonify(error="Not found"), 404
    body = request.get_json(force=True) or {}
    platform = body.get("platform")
    if platform not in ("instagram", "facebook", "tiktok"):
        return jsonify(error="Unknown platform"), 400
    if platform == "tiktok" and not body.get("privacy"):
        return jsonify(error="Choose who can see this video on TikTok."), 400
    if not clip_path(c).exists():
        return jsonify(error="The video file isn't on this laptop."), 400
    social = c.setdefault("social", {})
    if (social.get(platform) or {}).get("state") == "uploading":
        return jsonify(error="Already posting"), 400
    social[platform] = {"state": "uploading", "progress": 0}
    label = {"instagram": "Instagram Reels", "facebook": "Facebook Reels", "tiktok": "TikTok"}[platform]

    def run():
        try:
            prog = lambda f: social[platform].update(progress=round(f, 3))  # noqa: E731
            if platform == "tiktok":
                r = TT.post_video(c["campaign"], clip_path(c), post_text(c, campaign_by_id(c["campaign"]), "tiktok"), body["privacy"],
                                  bool(body.get("comment", True)), bool(body.get("duet", True)), bool(body.get("stitch", True)), prog)
            else:
                fn = META.post_instagram if platform == "instagram" else META.post_facebook
                r = fn(c["campaign"], clip_path(c), post_text(c, campaign_by_id(c["campaign"]), platform), prog)
            with LOCK:
                social[platform] = {"state": "done", "progress": 1, **r}
                c["posts"].append({"platform": label, "url": r["url"], "at": time.time(), "auto": True})
                c["status"] = "posted"
        except Exception as e:  # noqa: BLE001
            social[platform] = {"state": "error", "error": str(e)[:400]}
        save_db()

    threading.Thread(target=run, daemon=True).start()
    save_db()
    return jsonify(ok=True)


# ---------------------------------------------------------------- campaign branding files and zips
def _save_stream(dest_dir: Path, name: str) -> Path:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", Path(name or "file").name).strip() or "file"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / name
    k = 2
    while dest.exists():
        dest = dest_dir / f"{Path(name).stem} ({k}){Path(name).suffix}"; k += 1
    with open(dest, "wb") as fh:
        while True:
            chunk = request.stream.read(4 * 1024 * 1024)
            if not chunk:
                break
            fh.write(chunk)
    return dest


@APP.get("/api/campaigns/<cid>/assets")
def campaign_assets(cid):
    camp = campaign_by_id(cid)
    ad = assets_dir(camp["id"])
    files = []
    if ad.exists():
        for f in sorted(ad.iterdir()):
            if f.is_file():
                low = f.suffix.lower()
                files.append({"name": f.name, "kind": "image" if low in P.IMAGE_EXT else "video" if low in P.VIDEO_EXT else "other",
                              "size": f.stat().st_size})
    return jsonify(files=files, banner=camp.get("banner", ""), banner_pos=camp.get("banner_pos", "top"),
                   postroll=camp.get("postroll", ""), folder=str(ad))


@APP.get("/campaign-assets/<cid>/<name>")
def campaign_asset_file(cid, name):
    return send_from_directory(assets_dir(campaign_by_id(cid)["id"]), Path(name).name)


@APP.post("/api/campaigns/<cid>/assets")
def campaign_assets_upload(cid):
    """A banner image, a midroll/postroll video, or a zip of them. Videos in a zip that aren't named like
    branding are footage: they go to Find clips."""
    camp = campaign_by_id(cid)
    ad = assets_dir(camp["id"])
    f = _save_stream(ad / "_incoming", request.args.get("name") or "file")
    if f.stat().st_size == 0:
        f.unlink(missing_ok=True)
        return jsonify(error="That file was empty."), 400
    as_branding = request.args.get("as") == "branding"
    footage = P.DATA / "imports" / campaign_folder_name(camp["id"])
    if f.suffix.lower() in P.VIDEO_EXT and as_branding:
        t = ad / f.name
        shutil.move(str(f), str(t))
        res = {"videos": [], "assets": [t], "docs": []}
    else:
        res = P.unpack([f], footage, ad)
    shutil.rmtree(ad / "_incoming", ignore_errors=True)
    note = auto_branding(camp["id"], res["assets"])
    if res["videos"]:
        queue_footage({"campaign": camp["id"], "settings": {}}, res["videos"])
    return jsonify(ok=True, assets=len(res["assets"]), videos=len(res["videos"]), note=note)


@APP.post("/api/campaigns/<cid>/branding")
def campaign_branding(cid):
    b = request.get_json(force=True) or {}
    camp = campaign_by_id(cid)
    fields = {}
    for k in ("banner", "postroll"):
        if k in b:
            v = Path(b[k] or "").name
            if v and not (assets_dir(camp["id"]) / v).exists():
                return jsonify(error=f"{v} isn't in this campaign's files."), 400
            fields[k] = v
    if b.get("banner_pos") in ("top", "bottom", "off"):
        fields["banner_pos"] = b["banner_pos"]
    update_campaign(camp["id"], **fields)
    return jsonify(ok=True)


@APP.delete("/api/campaigns/<cid>/assets/<name>")
def campaign_asset_delete(cid, name):
    camp = campaign_by_id(cid)
    (assets_dir(camp["id"]) / Path(name).name).unlink(missing_ok=True)
    fields = {k: "" for k in ("banner", "postroll") if camp.get(k) == Path(name).name}
    if fields:
        update_campaign(camp["id"], **fields)
    return jsonify(ok=True)


STAGE_DIR = P.DATA / "staging"


@APP.post("/api/campaigns/zipimport")
def campaign_zip_import():
    """A campaign's whole zip: reads the brief documents in it to fill in the campaign, and keeps the
    branding files and footage until the campaign is saved."""
    token = uuid.uuid4().hex[:10]
    stage = STAGE_DIR / token
    f = _save_stream(stage / "upload", request.args.get("name") or "campaign.zip")
    if f.suffix.lower() != ".zip":
        shutil.rmtree(stage, ignore_errors=True)
        return jsonify(error="Choose a .zip file."), 400
    try:
        res = P.unpack([f], stage / "footage", stage / "assets")
    except Exception as e:  # noqa: BLE001
        shutil.rmtree(stage, ignore_errors=True)
        return jsonify(error=f"Couldn't open that zip: {str(e)[:150]}"), 400
    text = ""
    for d in res["docs"]:
        try:
            text += f"\n\n{d.stem}\n" + CI.text_from_file(d.name, d.read_bytes())
        except Exception as e:  # noqa: BLE001
            print("zip doc:", d, e, flush=True)
    nm = zip_campaign_name(f, request.args.get("name") or "")
    if len(text.strip()) >= 30:
        draft = CI.parse(text)
        if looks_like_code(draft.get("name", "")):
            draft["name"] = nm
    else:
        draft = CI.parse(f"{nm or 'New'} campaign\n{nm}")
        draft["name"] = nm  # may be empty: the form then asks for a name
    draft["id"] = re.sub(r"[^a-z0-9]+", "", draft["name"].lower())[:24] if draft["name"] else ""
    draft["stage"] = token
    draft["exists"] = draft.get("id") in {c["id"] for c in campaigns()}
    return jsonify(campaign=CI.with_brief_rules(draft), found={"videos": len(res["videos"]), "assets": len(res["assets"]), "docs": len(res["docs"])},
                   read_text=len(text.strip()) >= 30)


def looks_like_code(name: str) -> bool:
    """True for names that are file codes, not names: '4be4854a-5ec9-4fdc-...', 'IMG_2031', 'a1b2c3d4e5'."""
    n = re.sub(r"[\s_-]+", "", name or "")
    if not n:
        return True
    hexish = sum(ch in "0123456789abcdefABCDEF" for ch in n) / len(n)
    return (len(n) >= 12 and hexish > 0.85) or bool(re.fullmatch(r"(img|vid|dsc|mov|file|download|untitled)?\d*", n, re.I))


def zip_campaign_name(zpath: Path, upload_name: str) -> str:
    """A sensible campaign name from a zip: its single top folder (e.g. 'CS Land/'), else its file name,
    unless that's just a code. Empty if nothing usable, so the form asks for a name."""
    import zipfile
    cands = []
    try:
        with zipfile.ZipFile(zpath) as z:
            tops = {n.split("/")[0] for n in z.namelist() if "/" in n and not n.startswith("__MACOSX")}
            if len(tops) == 1:
                cands.append(next(iter(tops)))
    except Exception:  # noqa: BLE001
        pass
    cands.append(Path(upload_name or zpath.name).stem)
    for c in cands:
        c = re.sub(r"[-_]+", " ", c).strip()
        c = re.sub(r"\s*\(\d+\)$", "", c)
        if c and not looks_like_code(c):
            return c[:40]
    return ""


def apply_stage(cid: str, token: str) -> str:
    stage = STAGE_DIR / re.sub(r"[^a-f0-9]", "", token or "")
    if not token or not stage.exists():
        return ""
    ad = assets_dir(cid)
    ad.mkdir(parents=True, exist_ok=True)
    moved = []
    for f in (stage / "assets").glob("*") if (stage / "assets").exists() else []:
        if f.is_file():
            t = ad / f.name
            if not t.exists():
                shutil.move(str(f), str(t))
            moved.append(t)
    vids = []
    footage = P.DATA / "imports" / campaign_folder_name(cid)
    footage.mkdir(parents=True, exist_ok=True)
    for f in (stage / "footage").glob("*") if (stage / "footage").exists() else []:
        if f.is_file():
            t = footage / f.name
            if not t.exists():
                shutil.move(str(f), str(t))
            vids.append(t)
    shutil.rmtree(stage, ignore_errors=True)
    note = auto_branding(cid, moved)
    if vids:
        queue_footage({"campaign": cid, "settings": {}}, vids)
        note = (note + " " if note else "") + f"{len(vids)} video{'s' if len(vids) != 1 else ''} from the zip are being clipped."
    return note


# ---------------------------------------------------------------- campaigns from briefs
FOOTAGE_LINK_RX = re.compile(r"(drive|docs)\.google\.com/(drive/(u/\d+/)?folders|file)/|\.(zip|mp4|mov|mkv|webm|m4v)(\?\S*)?$"
                             r"|frame\.io|f\.io/|dropbox\.com|wetransfer|mega\.nz", re.I)


def import_from_links(urls: list):
    """Several links at once: briefs (Google Docs, campaign pages, PDFs) are read and combined; footage links
    (Drive folders and files, zips, videos) go straight into "Clip from" instead of being read as a brief."""
    urls = [u.strip().strip(",") for u in urls if re.match(r"^https?://", u.strip())]
    if not urls:
        return jsonify(error="Paste full links (starting with https://), one per line."), 400
    texts, footage, notes = [], [], []
    for u in dict.fromkeys(urls):
        if FOOTAGE_LINK_RX.search(u):
            footage.append(u)
            continue
        try:
            t = CI.text_from_url(u)
        except Exception as e:  # noqa: BLE001
            notes.append(f"Couldn't read {u[:60]}: {str(e)[:120]}")
            continue
        if re.search(r"accounts\.google\.com/(ServiceLogin|v3/signin)|Sign in - Google Accounts", t) or len(t.strip()) < 30:
            notes.append(f"{u[:60]} needs a sign-in, so it couldn't be read. In Google, set Share to 'Anyone with the link', or download it and upload the file.")
            continue
        texts.append(t)
    if texts:
        draft = CI.parse("\n\n".join(texts))
        st = DB["settings"]
        if st.get("use_ollama") and st.get("ollama_model"):
            draft = CI.refine_with_ollama("\n\n".join(texts), draft, st["ollama_model"])
    elif footage:
        draft = CI.parse("New campaign")
        draft.update(name="", id="")
        notes.append("Only footage links were pasted: type the campaign name and fill in the rest, or add the brief's link too.")
    else:
        return jsonify(error=" ".join(notes) or "Couldn't read any of those links."), 400
    draft["sources"] = list(dict.fromkeys([x for x in draft.get("sources", []) if "accounts.google.com" not in x] + footage))
    draft["exists"] = bool(draft.get("id")) and draft["id"] in {c["id"] for c in campaigns()}
    return jsonify(campaign=CI.with_brief_rules(draft), notes=notes, read=len(texts), footage=len(footage))


@APP.post("/api/campaigns/import")
def campaign_import():
    try:
        if request.files.get("file"):
            f = request.files["file"]
            text = CI.text_from_file(f.filename or "brief", f.read())
        else:
            body = request.get_json(force=True) or {}
            if body.get("url") or body.get("urls"):
                return import_from_links(body.get("urls") or str(body.get("url")).split())
            text = body.get("text", "")
        if len(text.strip()) < 30:
            return jsonify(error="Couldn't find readable text in that. Try a PDF, a Word file, a screenshot, or paste the text."), 400
        draft = CI.parse(text)
        st = DB["settings"]
        if st.get("use_ollama") and st.get("ollama_model"):
            draft = CI.refine_with_ollama(text, draft, st["ollama_model"])
        existing = {c["id"] for c in campaigns()}
        if draft["id"] in existing:
            draft["exists"] = True
        return jsonify(campaign=CI.with_brief_rules(draft))
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        return jsonify(error=str(e)[:300]), 400


@APP.post("/api/campaigns/upsert")
def campaign_upsert():
    c = (request.get_json(force=True) or {}).get("campaign") or {}
    if not c.get("name"):
        return jsonify(error="Give the campaign a name."), 400
    c["id"] = re.sub(r"[^a-z0-9]+", "", (c.get("id") or c["name"]).lower())[:24] or uuid.uuid4().hex[:6]
    c.pop("exists", None)
    stage = c.pop("stage", None)
    for k in ("sources", "hashtags", "extra_tags", "keywords", "look_for", "platforms", "rules"):
        v = c.get(k) or []
        c[k] = [x.strip() for x in (v if isinstance(v, list) else str(v).splitlines()) if str(x).strip()]
    c["hashtags"] = [h if h.startswith(("#", "@")) else "#" + h for h in c["hashtags"]]
    c["extra_tags"] = [h if h.startswith(("#", "@")) else "#" + h for h in c["extra_tags"]]
    c["submit_within_min"] = int(c.get("submit_within_min") or 0)
    c.pop("auto_summary", None)
    if c.get("brief") and not c.get("brief_auto"):
        c = CI.with_brief_rules(c); c.pop("auto_summary", None)
    c.setdefault("look_for_short", "funny, memorable or quotable")
    c.setdefault("handle_base", c["id"][:14])
    lst = campaigns()
    idx = next((i for i, x in enumerate(lst) if x["id"] == c["id"]), None)
    if idx is None:
        lst.insert(0, c)
    else:
        lst[idx] = {**lst[idx], **c}
    write_campaigns_text(json.dumps(lst, indent=2), encoding="utf-8")
    with LOCK:
        DB["campaign"] = c["id"]
    save_db()
    note = apply_stage(c["id"], stage) if stage else ""
    brief_note = apply_brief_settings(c["id"], c, force=True)
    return jsonify(ok=True, id=c["id"], note=" ".join(x for x in (note, brief_note) if x))


def apply_brief_settings(cid: str, c: dict, force: bool = False) -> str:
    """Puts the brief's clip length and logo rule into the campaign's own settings."""
    if not c.get("clip_min") and not c.get("keep_logo"):
        return ""
    with LOCK:
        own = DB.setdefault("camp_amounts", {}).setdefault(cid, dict(amounts_for(cid)))
        a, b = (c.get("brief_len") or [None, None])
        cur_lo, cur_hi = float(own.get("min_len") or 0), float(own.get("max_len") or 0)
        outside = (a and cur_lo < a) or (b and cur_hi > b) or not cur_lo
        changed = []
        if c.get("clip_min") and (force or outside):
            own["min_len"], own["max_len"] = c["clip_min"], c["clip_max"]
            changed.append(f"clips {c['clip_min']} to {c['clip_max']} s")
        if c.get("keep_logo") and own.get("layout") in (None, "", "auto", "face"):
            own["layout"] = "fit"
            changed.append("full-frame layout")
    save_db()
    return ("Set from the brief: " + ", ".join(changed) + ".") if changed else ""


def brief_migrate():
    """Campaigns saved before Clip Engine read briefs for settings: read theirs once now. Ones added from
    New campaigns first fetch their full brief (older versions only kept the short blurb)."""
    lst, changed = campaigns(), False
    for i, c in enumerate(lst):
        m = re.search(r"contentrewards\.com/c/campaigns/([\w-]+)", c.get("join_url") or "")
        if m and int(c.get("brief_v") or 0) < 2:
            try:
                page = FIND.campaign_page({"id": m.group(1), "url": c["join_url"]})
            except Exception:  # noqa: BLE001
                page = {}
            if page.get("text"):
                c["brief"] = (c.get("brief") or "") + "\n\nFULL BRIEF:\n" + page["text"]
                c.pop("brief_auto", None)
                c["brief_v"] = 2
                lst[i] = c
                changed = True
        if c.get("brief") and not c.get("brief_auto"):
            try:
                lst[i] = CI.with_brief_rules(c); lst[i].pop("auto_summary", None)
                apply_brief_settings(c["id"], lst[i])
                changed = True
            except Exception as e:  # noqa: BLE001
                print("brief rules:", c.get("id"), e, flush=True)
    if changed:
        write_campaigns_text(json.dumps(lst, indent=2), encoding="utf-8")


@APP.delete("/api/campaigns/<cid>")
def campaign_delete(cid):
    lst = campaigns()
    if len(lst) <= 1:
        return jsonify(error="Keep at least one campaign."), 400
    lst = [c for c in lst if c["id"] != cid]
    write_campaigns_text(json.dumps(lst, indent=2), encoding="utf-8")
    with LOCK:
        if DB.get("campaign") == cid:
            DB["campaign"] = lst[0]["id"]
    save_db()
    return jsonify(ok=True)


# ---------------------------------------------------------------- channel kit
def _kit_names(camp):
    acc = DB.setdefault("accounts", {}).get(camp["id"], {})
    names = _campaign_names(camp)
    return acc.get("display") or names["displays"][0], acc.get("handle") or names["handles"][0]


@APP.get("/api/kit")
def kit_get():
    camp = campaign_by_id(request.args.get("campaign") or DB.get("campaign") or campaigns()[0]["id"])
    display, handle = _kit_names(camp)
    d = KIT.KIT_DIR / camp["id"]
    imgs = sorted([p.name for p in d.glob("*.png")], key=lambda n: (d / n).stat().st_mtime, reverse=True) if d.exists() else []
    return jsonify(texts=KIT.texts(camp, display, handle), images=[{"name": n, "kind": "banner" if n.startswith("banner") else "avatar",
                                                                    "url": f"/kit/{camp['id']}/{n}"} for n in imgs[:14]])


@APP.post("/api/kit/generate")
def kit_generate():
    body = request.get_json(force=True) or {}
    camp = campaign_by_id(body.get("campaign"))
    display, _ = _kit_names(camp)
    seed = int(body.get("seed") or int(time.time()) % 100000)
    d = KIT.KIT_DIR / camp["id"]
    if d.exists():
        for f in d.glob("*.png"):
            f.unlink(missing_ok=True)
    try:
        KIT.avatars(camp, display, seed)
        KIT.banners(camp, display, seed)
        clip = next((c for c in DB["clips"] if c["campaign"] == camp["id"] and clip_path(c).exists()), None)
        if clip:
            KIT.avatar_from_clip(camp, clip_path(clip), min(2.0, (clip["end"] - clip["start"]) / 2), seed)
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        return jsonify(error=str(e)[:300]), 500
    return jsonify(ok=True, from_clip=bool(clip))


@APP.get("/kit/<cid>/<name>")
def kit_file(cid, name):
    return send_from_directory(KIT.KIT_DIR / Path(cid).name, Path(name).name, as_attachment=request.args.get("download") == "1")


# ---------------------------------------------------------------- campaign finder (contentrewards.com/discover)
FINDER_EVERY = 3 * 3600
FINDER_WAKE = threading.Event()


def _camp_id(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.lower())[:24]


def finder_matches(it: dict, st: dict) -> bool:
    plats = st.get("finder_platforms") or []
    if plats and it.get("platforms") and not any(p in it["platforms"] for p in plats):
        return False
    if it.get("type") == "cpm":
        if (it.get("rate") or 0) < float(st.get("finder_min_rate") or 0):
            return False
    elif not st.get("finder_pool", True):
        return False
    if it.get("budget_left") is not None and it["budget_left"] < float(st.get("finder_min_budget") or 0):
        return False
    if st.get("finder_hide_apply") and it.get("requires_application"):
        return False
    if st.get("finder_no_draft") and it.get("draft_first"):
        return False
    return True


FINDER_STATE = {"busy": False, "msg": ""}


def finder_refresh():
    if FINDER_STATE["busy"]:
        raise RuntimeError("Already checking. Give it a minute.")
    FINDER_STATE["busy"], FINDER_STATE["busy_soon"] = True, False
    try:
        known = (DB.get("finder") or {}).get("agencies", [])
        items, agencies, problems = FIND.fetch_everything(progress=lambda m: FINDER_STATE.__setitem__("msg", m), known_agencies=known)
    finally:
        FINDER_STATE["busy"], FINDER_STATE["msg"] = False, ""
    items = [it for it in items if it.get("budget_left") is None or it["budget_left"] > 1]  # out of budget: nothing left to earn
    t = time.time()
    with LOCK:
        f = DB.setdefault("finder", {"campaigns": {}, "hidden": [], "seen": []})
        f["agencies"] = agencies
        f["sources"] = sorted({it.get("source", "whop") for it in items})  # sources read successfully this time
        live = set()
        for it in items:
            old = f["campaigns"].get(it["id"], {})
            it["first_seen"] = old.get("first_seen", t)
            f["campaigns"][it["id"]] = it
            live.add(it["id"])
        for cid, it in list(f["campaigns"].items()):
            it["live"] = cid in live
            if not it["live"] and (t - it.get("first_seen", t) > 14 * 86400 or it.get("source", "whop") in f["sources"]):
                del f["campaigns"][cid]  # ended or out of budget: forget it
        f["checked"], f["error"] = t, "; ".join(problems)
    save_db()


def finder_loop():
    time.sleep(20)
    while True:
        f = DB.get("finder") or {}
        due = time.time() - f.get("checked", 0) >= FINDER_EVERY
        if due or FINDER_WAKE.is_set():
            FINDER_WAKE.clear()
            try:
                finder_refresh()
            except Exception as e:  # noqa: BLE001
                with LOCK:
                    DB.setdefault("finder", {"campaigns": {}, "hidden": [], "seen": []})["error"] = str(e)[:200]
                    DB["finder"]["checked"] = time.time()
                print("finder:", e, flush=True)
        FINDER_WAKE.wait(300)


@APP.get("/api/finder")
def finder_list():
    with LOCK:
        f = DB.get("finder") or {"campaigns": {}, "hidden": [], "seen": []}
        st = DB["settings"]
        mine = {c["id"] for c in campaigns()}
        hidden, seen = set(f.get("hidden", [])), set(f.get("seen", []))
        out = []
        for it in f.get("campaigns", {}).values():
            x = dict(it)
            x["name"] = FIND.clean_name(it["title"], it.get("brand", ""))
            x["added"] = _camp_id(x["name"]) in mine
            x["match"] = finder_matches(it, st)
            x["hidden"] = it["id"] in hidden
            x["new"] = it["id"] not in seen
            out.append(x)
        out.sort(key=lambda x: (not x.get("live", True), not x["match"], -(x.get("rate") or 0), -(x.get("budget_left") or 0)))
        return jsonify(campaigns=out, checked=f.get("checked", 0), error=f.get("error", ""), sources=f.get("sources", []), busy=FINDER_STATE["busy"] or FINDER_STATE.get("busy_soon", False),
                       progress=FINDER_STATE["msg"], agencies=len(f.get("agencies", [])),
                       new=sum(1 for x in out if x["new"] and x["match"] and not x["hidden"] and x.get("live", True) and not x["added"]))


@APP.post("/api/finder/refresh")
def finder_refresh_route():
    try:
        finder_refresh()
    except Exception as e:  # noqa: BLE001
        return jsonify(error=f"Couldn't load the campaign list: {str(e)[:200]}"), 400
    return finder_list()


@APP.post("/api/finder/start")
def finder_start():
    if not FINDER_STATE["busy"]:
        FINDER_WAKE.set()
        FINDER_STATE["busy_soon"] = True
    return jsonify(ok=True)


@APP.post("/api/finder/mark")
def finder_mark():
    b = request.get_json(force=True) or {}
    with LOCK:
        f = DB.setdefault("finder", {"campaigns": {}, "hidden": [], "seen": []})
        if b.get("seen") == "all":
            f["seen"] = list(f.get("campaigns", {}))
        if b.get("hide"):
            f.setdefault("hidden", []).append(b["hide"])
        if b.get("unhide"):
            f["hidden"] = [x for x in f.get("hidden", []) if x != b["unhide"]]
    save_db()
    return jsonify(ok=True)


@APP.post("/api/finder/import")
def finder_import():
    cid = (request.get_json(force=True) or {}).get("id")
    with LOCK:
        it = dict((DB.get("finder") or {}).get("campaigns", {}).get(cid) or {})
    if not it:
        return jsonify(error="That campaign isn't in the list any more. Press Check now."), 404
    text = FIND.brief_text(it)
    page = FIND.campaign_page(it)  # the full brief: length, who to tag, links, rules
    if page.get("text") and page["text"][:200] not in text:
        text += "\n\nFULL BRIEF:\n" + page["text"]
    if page.get("refs"):
        text += "\n\nReference materials:\n" + "\n".join(page["refs"])
    read_rules = []
    for u in FIND.rules_links(it):
        try:
            extra = CI.text_from_url(u)
            if len(extra.strip()) > 80:
                text += "\n\nRULES PAGE (" + u + "):\n" + extra[:20000]
                read_rules.append(u)
        except Exception as e:  # noqa: BLE001
            print("finder rules link:", u, e, flush=True)
    draft = CI.parse(text)
    name = FIND.clean_name(it["title"], it.get("brand", ""))
    draft["name"] = name
    draft["id"] = _camp_id(name)
    plats = [FIND.PLATFORM_NAMES.get(p, p) for p in it.get("platforms", [])]
    if plats:
        draft["platforms"] = plats
    bits = []
    if it.get("type") == "cpm" and it.get("rate_label"):
        bits.append(f"{it['rate_label']} per 1K views")
    elif it.get("type") == "pool" and it.get("budget_total"):
        bits.append(f"${it['budget_total']:,.0f} prize pool (top clips share it)")
    if isinstance(it.get("budget_left"), (int, float)):
        bits.append(f"${it['budget_left']:,.0f} budget left")
    if draft.get("pay") and draft["pay"] not in " · ".join(bits):
        bits.append(draft["pay"])
    draft["pay"] = " · ".join(bits)
    draft["join_url"] = it["url"]
    if not draft.get("niche") and it.get("category"):
        draft["niche"] = it["category"]
    site = "Vyro" if it.get("source") == "vyro" else "Whop"
    if it.get("source") == "vyro":
        draft["hashtags"] = it.get("hashtags") or draft.get("hashtags", [])
        draft["rules"] = [ln for ln in it.get("description", "").split("\n") if ln.strip()]
        draft["sources"] = []  # Vyro footage is on Frame.io: download it there, then drag it into Clip Engine
        if it.get("min_views"):
            draft["pay"] += f" · {it['min_views']:,} view minimum per clip"
    if it.get("requires_application"):
        draft.setdefault("rules", []).insert(0, f"You must apply and be accepted on {site} before posting")
    draft["exists"] = draft["id"] in {c["id"] for c in campaigns()}
    draft["read_rules"] = read_rules
    draft["brief_v"] = 2
    df = page.get("draft_first") if page.get("draft_first") is not None else it.get("draft_first")
    if df is not None:
        draft["draft_first"] = bool(df)
    draft["description"] = it.get("description", "")
    return jsonify(campaign=CI.with_brief_rules(draft))


# ---------------------------------------------------------------- shared clips folder (OneDrive / Google Drive)
FOLDER_STATE = {"busy": False, "msg": "", "error": ""}


def apply_clips_folder():
    f = (DB["settings"].get("clips_folder") or "").strip()
    if f and Path(f).is_dir():
        P.CLIP_DIR = Path(f)
    else:
        P.CLIP_DIR = P.DATA / "clips"
    P.CLIP_DIR.mkdir(parents=True, exist_ok=True)


def cloud_folder_suggestions() -> list[dict]:
    out = []
    home = Path.home()
    for env in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        v = os.environ.get(env)
        if v and Path(v).is_dir() and not any(o["path"] == v for o in out):
            out.append({"name": "OneDrive" if env != "OneDriveCommercial" else "OneDrive (work)", "path": v})
    cands = [home / "Google Drive" / "My Drive", home / "Google Drive", home / "My Drive"]
    if os.name == "nt":
        cands += [Path(f"{d}:/My Drive") for d in "DEFGHIJKLMNOPQRSTUVWXYZ"]
    for cnd in cands:
        try:
            if cnd.is_dir():
                out.append({"name": "Google Drive", "path": str(cnd)})
                break
        except OSError:
            pass
    if (home / "Dropbox").is_dir():
        out.append({"name": "Dropbox", "path": str(home / "Dropbox")})
    return out


def move_clips_to(target: Path):
    """Moves every clip video into the new folder (keeping Campaign/Title.mp4), then switches to it."""
    FOLDER_STATE.update(busy=True, msg="Moving clips", error="")
    try:
        target.mkdir(parents=True, exist_ok=True)
        old = P.CLIP_DIR
        files = [f for f in old.rglob("*.mp4")] if old.exists() and old.resolve() != target.resolve() else []
        for i, f in enumerate(files):
            rel = f.relative_to(old)
            dst = target / rel
            FOLDER_STATE["msg"] = f"Moving clip {i + 1} of {len(files)}"
            if dst.exists():
                continue  # already there (e.g. synced from another computer)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(f), str(dst))
        with LOCK:
            DB["settings"]["clips_folder"] = str(target)
        save_db()
        apply_clips_folder()
        FOLDER_STATE["msg"] = f"Done. {len(files)} clip(s) moved."
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        FOLDER_STATE["error"] = f"Couldn't move the clips: {str(e)[:200]}"
    finally:
        FOLDER_STATE["busy"] = False


@APP.get("/api/clipsfolder")
def clips_folder_get():
    return jsonify(path=str(P.CLIP_DIR), custom=bool(DB["settings"].get("clips_folder")), suggestions=cloud_folder_suggestions(),
                   **FOLDER_STATE)


@APP.post("/api/clipsfolder")
def clips_folder_set():
    b = request.get_json(force=True) or {}
    if FOLDER_STATE["busy"]:
        return jsonify(error="Still moving clips. Wait a moment."), 409
    if b.get("reset"):
        target = P.DATA / "clips"
    else:
        base = (b.get("path") or "").strip().strip('"')
        if b.get("pick"):
            try:
                import tkinter as tk
                from tkinter import filedialog
                root = tk.Tk(); root.withdraw(); root.attributes("-topmost", True)
                base = filedialog.askdirectory(title="Choose a folder that OneDrive or Google Drive syncs") or ""
                root.destroy()
            except Exception as e:  # noqa: BLE001
                return jsonify(error=f"Couldn't open the folder picker ({e}). Paste the folder path instead."), 400
            if not base:
                return jsonify(error="No folder chosen."), 400
        if not base or not Path(base).is_dir():
            return jsonify(error="That folder doesn't exist on this computer."), 400
        target = Path(base) if Path(base).name == "Clip Engine clips" else Path(base) / "Clip Engine clips"
    threading.Thread(target=move_clips_to, args=(target,), daemon=True).start()
    return jsonify(ok=True, path=str(target))


# ---------------------------------------------------------------- cloud sync
SYNC = CS.Sync(P.DATA / "sync.json")


def _sync_snapshot() -> dict:
    with LOCK:
        snap = {
            "campaigns": {c["id"]: c for c in campaigns()},
            "clips": {c["id"]: {k: v for k, v in c.items() if k not in CS.LOCAL_CLIP_FIELDS} for c in DB["clips"]},
            "settings": {k: v for k, v in DB["settings"].items() if k not in CS.LOCAL_SETTINGS},
            "accounts": DB.get("accounts", {}),
        }
        return json.loads(json.dumps(snap))


def _sync_apply(merged: dict, snap: dict):
    def same(a, b):
        return CS._h(CS._strip_meta(a)) == CS._h(CS._strip_meta(b))

    def combine(sec, current: dict) -> dict:
        """merged result, but keep anything that changed here while the sync was talking to the server"""
        m, sn = merged.get(sec, {}), snap.get(sec, {})
        out = {}
        for k, v in current.items():
            if k not in sn or not same(v, sn[k]):
                out[k] = v  # new or edited during the sync: keep, it goes up next time
            elif k in m:
                out[k] = m[k]
        for k, v in m.items():
            if k not in current and k not in sn:
                out[k] = v  # from another computer
        return out

    with LOCK:
        # campaigns
        cur = {c["id"]: c for c in campaigns()}
        newc = combine("campaigns", cur)
        if newc and not same(newc, cur):
            order = [k for k in cur if k in newc] + [k for k in newc if k not in cur]
            write_campaigns_text(json.dumps([newc[k] for k in order], indent=2), encoding="utf-8")
        # clips: keep this computer's own fields; delete files of clips deleted on another computer
        curc = {c["id"]: c for c in DB["clips"]}
        view = {k: {kk: vv for kk, vv in c.items() if kk not in CS.LOCAL_CLIP_FIELDS} for k, c in curc.items()}
        newv = combine("clips", view)
        clips = []
        for k, v in newv.items():
            loc = curc.get(k, {})
            nc = {**v, **{f: loc[f] for f in CS.LOCAL_CLIP_FIELDS if f in loc}}
            if loc and loc.get("file") != nc.get("file"):
                # moved to another campaign on another computer: move this computer's copy too
                src, dst = clip_path(loc), clip_path(nc)
                if src.exists() and not dst.exists():
                    try:
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(src), str(dst))
                    except OSError:
                        traceback.print_exc()
            clips.append(nc)
        # a clip "recovered" from the shared folder on this computer that turns out to be another computer's clip
        by_file = {}
        for c in clips:
            by_file.setdefault(c.get("file", "").lower(), []).append(c)
        for group in by_file.values():
            if len(group) > 1:
                # every laptop must pick the same one: prefer a real (not recovered) record, then the lowest id
                keep = min(group, key=lambda c: (c.get("source_title") == "(recovered clip)", c["id"]))
                for c in group:
                    if c is not keep:
                        clips.remove(c)
                        newv.pop(c["id"], None)
        still_used = {c.get("file", "").lower() for c in clips}
        for k, c in curc.items():
            if k not in newv:
                if c.get("file", "").lower() in still_used:
                    continue
                for f in (clip_path(c), thumb_path(c)):
                    try:
                        f.unlink()
                    except OSError:
                        pass
        clips.sort(key=lambda c: c.get("created", 0), reverse=True)
        DB["clips"] = clips
        # settings and accounts
        curs = {k: v for k, v in DB["settings"].items() if k not in CS.LOCAL_SETTINGS}
        for k, v in combine("settings", curs).items():
            DB["settings"][k] = v
        DB["accounts"] = combine("accounts", DB.get("accounts", {}))
        tmp = DB_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(DB, indent=1), encoding="utf-8")
        tmp.replace(DB_PATH)


# The Meta app keys and the Google sign-in file belong to Rick's account, not to one laptop: they ride along in
# the synced settings, so setting them up once covers every laptop that signs in to Clip Engine.
_META_KEYS = ("app_id", "app_secret", "ig_app_id", "ig_app_secret")


def share_keys():
    """Copies this laptop's app keys into the synced settings (after saving them, and at start-up)."""
    changed = False
    with LOCK:
        st = DB["settings"]
        cfg = {k: v for k, v in META.app_config().items() if k in _META_KEYS and v}
        if cfg and {k: v for k, v in (st.get("_meta_app") or {}).items()} != {**(st.get("_meta_app") or {}), **cfg}:
            st["_meta_app"] = {**(st.get("_meta_app") or {}), **cfg}; changed = True
        tcfg = TT.app_config()
        if tcfg.get("client_key") and st.get("_tiktok_app") != tcfg:
            st["_tiktok_app"] = tcfg; changed = True
        try:
            sec = json.loads(YT.SECRET.read_text(encoding="utf-8")) if YT.SECRET.exists() else None
        except Exception:  # noqa: BLE001
            sec = None
        if sec and st.get("_yt_secret") != sec:
            st["_yt_secret"] = sec; changed = True
        if changed:
            save_db()


def restore_keys():
    """Writes app keys that came from another laptop into this laptop's files (only fills in what's missing)."""
    st = DB["settings"]
    ma = st.get("_meta_app") or {}
    if ma:
        cfg = META.app_config()
        add = {k: v for k, v in ma.items() if k in _META_KEYS and v and not cfg.get(k)}
        if add:
            cfg.update(add)
            META.CONFIG.write_text(json.dumps(cfg), encoding="utf-8")
    ta = st.get("_tiktok_app") or {}
    if ta.get("client_key") and not TT.has_app():
        try:
            TT.save_app(ta.get("client_key", ""), ta.get("client_secret", ""))
        except Exception:  # noqa: BLE001
            traceback.print_exc()
    ys = st.get("_yt_secret")
    if ys and not YT.SECRET.exists():
        try:
            YT.save_secret(json.dumps(ys))
        except Exception:  # noqa: BLE001
            traceback.print_exc()


def sync_now():
    share_keys()
    SYNC.run(_sync_snapshot, _sync_apply)
    restore_keys()


def sync_loop():
    while True:
        SYNC_WAKE.wait(60)
        if SYNC_WAKE.is_set():
            time.sleep(8)  # let a burst of changes settle
        SYNC_WAKE.clear()
        if SYNC.signed_in:
            try:
                sync_now()
            except Exception as e:  # noqa: BLE001
                print("sync:", e, flush=True)


@APP.get("/api/sync")
def sync_status():
    return jsonify(SYNC.status())


@APP.post("/api/sync/login")
def sync_login():
    b = request.get_json(force=True) or {}
    try:
        SYNC.login(b.get("email", ""), b.get("password", ""), bool(b.get("create")))
        sync_now()
    except CS.SyncError as e:
        return jsonify(error=str(e)), 400
    return jsonify(SYNC.status())


@APP.post("/api/sync/now")
def sync_now_route():
    try:
        sync_now()
    except CS.SyncError as e:
        return jsonify(error=str(e)), 400
    return jsonify(SYNC.status())


@APP.post("/api/sync/logout")
def sync_logout():
    SYNC.logout()
    return jsonify(SYNC.status())


def selftest() -> int:
    """Checks every heavy dependency loads. Used by the Windows build to test the exe."""
    import cv2
    import faster_whisper  # noqa: F401
    import yt_dlp  # noqa: F401
    ok = True
    checks = {
        "ffmpeg": Path(P.FFMPEG).exists() or bool(P.shutil.which(P.FFMPEG)),
        "ffmpeg captions (ass filter)": P.CAN_CAPTION,
        "face detection": hasattr(cv2, "CascadeClassifier") and not cv2.CascadeClassifier(
            os.path.join(cv2.data.haarcascades, "haarcascade_frontalface_default.xml")).empty(),
        "screen files": (P.APP_DIR / "static" / "index.html").exists(),
        "caption font": (P.FONT_DIR / "Poppins-Bold.ttf").exists(),
        "campaigns": bool(campaigns()),
        "tray icon image": (P.APP_DIR / "tray.png").exists(),
    }
    try:
        import gdown  # noqa: F401
        from gdown import download, download_folder  # noqa: F401
        checks["google drive download"] = True
    except Exception as e:  # noqa: BLE001
        print("gdown import error:", e)
        checks["google drive download"] = False
    if os.name == "nt":
        try:
            import pystray  # noqa: F401
            checks["system tray"] = True
        except Exception as e:  # noqa: BLE001
            print("tray import error:", e)
            checks["system tray"] = False
    try:
        from PIL import Image
        import pypdfium2  # noqa: F401
        import docx  # noqa: F401
        CI._ocr()
        checks["read campaign briefs (PDF, Word, scans)"] = True
        checks["channel kit images"] = Path(KIT.FONT).exists() and Image.new("RGB", (4, 4)) is not None
    except Exception as e:  # noqa: BLE001
        print("brief/kit import error:", e)
        checks["read campaign briefs (PDF, Word, scans)"] = False
    try:
        import google_auth_oauthlib.flow  # noqa: F401
        from googleapiclient.discovery import build
        build("youtube", "v3", developerKey="selftest", static_discovery=True, cache_discovery=False)
        checks["youtube upload"] = True
    except Exception as e:  # noqa: BLE001
        print("youtube import error:", e)
        checks["youtube upload"] = False
    try:
        from faster_whisper.utils import get_assets_path
        import onnxruntime  # noqa: F401  (voice detection)
        checks["transcription files"] = any(Path(get_assets_path()).glob("*.onnx"))
    except Exception as e:  # noqa: BLE001
        print("transcription import error:", e)
        checks["transcription files"] = False
    for k, v in checks.items():
        print(f"{'OK  ' if v else 'FAIL'} {k}")
        ok = ok and bool(v)
    print("SELFTEST", "PASSED" if ok else "FAILED")
    return 0 if ok else 1


def _already_running(port: int) -> bool:
    """True only if the SAME version of Clip Engine is already running and answering."""
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=4) as r:
            return r.status == 200 and json.loads(r.read()).get("version") == APP_VERSION
    except Exception:  # noqa: BLE001
        return False


def _close_other_copies():
    """Closes older or stuck ClipEngine.exe copies so this one can take over (Windows exe only)."""
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return
    mine = {os.getpid(), os.getppid()}
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              "Get-CimInstance Win32_Process -Filter \"Name='ClipEngine.exe'\" | ForEach-Object { \"$($_.ProcessId) $($_.ParentProcessId)\" }"],
                             capture_output=True, text=True, timeout=40, creationflags=P._NO_WINDOW).stdout
    except Exception:  # noqa: BLE001  PowerShell can be very slow on a busy PC: fall back to tasklist
        try:
            rows = subprocess.run(["tasklist", "/FI", "IMAGENAME eq ClipEngine.exe", "/FO", "CSV", "/NH"],
                                  capture_output=True, text=True, timeout=20, creationflags=P._NO_WINDOW).stdout
            out = "\n".join(f"{r.split(',')[1].strip(chr(34))} 0" for r in rows.splitlines() if r.count(",") >= 2)
        except Exception as e:  # noqa: BLE001
            print(f"Couldn't check for other Clip Engine copies ({type(e).__name__}); carrying on", flush=True)
            return
    others = []
    for row in out.strip().splitlines():
        try:
            pid, ppid = (int(x) for x in row.split())
        except ValueError:
            continue
        if pid in mine or ppid == os.getpid():
            continue
        others.append(pid)
    for pid in others:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, creationflags=P._NO_WINDOW)
    if others:
        print(f"Closed {len(others)} older Clip Engine process(es)", flush=True)
        time.sleep(2)


def _port_free(port: int) -> bool:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sk:
        return sk.connect_ex(("127.0.0.1", port)) != 0


def _run_tray(url: str, stop) -> bool:
    """Shows Clip Engine in the Windows system tray. Returns False if a tray isn't available."""
    if os.environ.get("CLIP_ENGINE_NO_TRAY"):
        return False
    try:
        import pystray
        from PIL import Image
        img = Image.open(P.APP_DIR / "tray.png")
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        return False

    def open_app(icon=None, item=None):
        webbrowser.open(url)

    def open_folder_(icon=None, item=None):
        try:
            open_path(P.CLIP_DIR)
        except Exception:  # noqa: BLE001
            traceback.print_exc()

    def quit_app(icon, item=None):
        icon.visible = False
        icon.stop()
        stop()

    menu = pystray.Menu(pystray.MenuItem("Open Clip Engine", open_app, default=True),
                        pystray.MenuItem("Open clips folder", open_folder_),
                        pystray.Menu.SEPARATOR,
                        pystray.MenuItem("Quit Clip Engine", quit_app))
    icon = pystray.Icon("ClipEngine", img, "Clip Engine", menu)

    def ready(ic):
        ic.visible = True
        try:
            ic.notify("Clip Engine is running. Click this icon to open it, right-click to quit.", "Clip Engine")
        except Exception:  # noqa: BLE001
            pass
    try:
        icon.run(setup=ready)
        return True
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        return False


if __name__ == "__main__":
    if "--background" in sys.argv:  # started with Windows: no browser window, just the tray icon
        os.environ["CLIP_ENGINE_NO_BROWSER"] = "1"
    if "--selftest" in sys.argv:
        code = selftest()
        try:
            (P.DATA / "selftest.txt").write_text("PASSED" if code == 0 else "FAILED", encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
        sys.exit(code)
    port = PORT
    if not _already_running(port):
        _close_other_copies()
    if _already_running(port):
        # Clip Engine is already open: just show it
        if not os.environ.get("CLIP_ENGINE_NO_BROWSER"):
            webbrowser.open(f"http://127.0.0.1:{port}")
        sys.exit(0)
    # after an update the old copy can take a few seconds to let go of the address: wait for it, so the
    # open page and the Whop helper find Clip Engine where they left it
    for _ in range(40 if os.environ.get("CLIP_ENGINE_NO_BROWSER") else 6):
        if _port_free(port):
            break
        time.sleep(1)
    while not _port_free(port) and port < PORT + 10:
        port += 1
    apply_clips_folder()
    organise_clips()
    try:
        if recover_clips():
            organise_clips()
        clean_old_captions()
        restore_set_aside_campaigns()
        try:
            restore_keys(); share_keys()
        except Exception:  # noqa: BLE001
            traceback.print_exc()
    except Exception:  # noqa: BLE001
        traceback.print_exc()
    QUEUE.extend(i for i in RESUME_AT_START if i not in QUEUE)
    threading.Thread(target=worker, daemon=True).start()
    if RESUME_AT_START:
        WAKE.set()
    threading.Thread(target=auto_loop, daemon=True).start()
    threading.Thread(target=watcher, daemon=True).start()
    threading.Thread(target=sync_loop, daemon=True).start()
    threading.Thread(target=finder_loop, daemon=True).start()
    def _bm():
        try:
            brief_migrate()
        except Exception as e:  # noqa: BLE001
            print("brief rules:", e, flush=True)
    threading.Thread(target=_bm, daemon=True).start()  # reads briefs online: don't hold up starting
    threading.Thread(target=auto_update_loop, daemon=True).start()
    app_updater.clean_leftovers()
    threading.Thread(target=fix_sworn_clips, daemon=True).start()
    SYNC_WAKE.set()
    url = f"http://127.0.0.1:{port}"
    from werkzeug.serving import make_server
    globals()["RUN_PORT"] = port
    try:  # the whole network, so your phone and other laptops can sign in and use it too
        srv = make_server("0.0.0.0", port, APP, threaded=True)
    except OSError:
        srv = make_server("127.0.0.1", port, APP, threaded=True)
    print(f"Clip Engine is running at {url}", flush=True)
    if not os.environ.get("CLIP_ENGINE_NO_BROWSER"):
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()

    def stop():
        threading.Thread(target=srv.shutdown, daemon=True).start()
        threading.Timer(1.5, lambda: os._exit(0)).start()

    if getattr(sys, "frozen", False):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        if not _run_tray(url, stop):
            while True:  # no tray available: keep serving
                time.sleep(3600)
        os._exit(0)
    else:
        print("  Keep this window open while you use it. Press Ctrl+C to stop.", flush=True)
        srv.serve_forever()
