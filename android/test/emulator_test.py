"""Installs Clip Engine on the running emulator, makes clips from a video, and checks what comes out."""
import json
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

apk, video, out = sys.argv[1], sys.argv[2], Path(sys.argv[3])
out.mkdir(exist_ok=True)
PKG = "au.clipengine.app"
BASE = "http://127.0.0.1:5050"
key = ""


def adb(*a, text=True, check=True):
    return subprocess.run(["adb", *a], capture_output=True, text=text, check=check).stdout


def shot(name):
    (out / f"{name}.png").write_bytes(adb("exec-out", "screencap", "-p", text=False))
    r = subprocess.run(["tesseract", str(out / f"{name}.png"), "-", "--psm", "11"], capture_output=True, text=True)
    print(f"[screen {name}]", " / ".join(x.strip() for x in r.stdout.splitlines() if len(x.strip()) > 3)[:900], flush=True)


def call(path, body=None, data=None, raw=False):
    r = urllib.request.Request(BASE + path, data=data if data is not None else json.dumps(body).encode() if body is not None else None,
                               headers={"cookie": f"ce_key={key}", "content-type": "application/json"})
    with urllib.request.urlopen(r, timeout=300) as f:
        b = f.read()
    return b if raw else json.loads(b)


def tap(text, swipe=False):
    """Finds a word on the screen by reading it, and presses it (the last match, so CLIPS is not FIND CLIPS)."""
    def find(word):
        (out / "tap.png").write_bytes(adb("exec-out", "screencap", "-p", text=False))
        rows = subprocess.run(["tesseract", str(out / "tap.png"), "-", "--psm", "11", "tsv"], capture_output=True, text=True).stdout.splitlines()[1:]
        hits = [r.split("\t") for r in rows if r.split("\t")[-1].strip().upper() == word]
        hits = [(int(h[6]) + int(h[8]) // 2, int(h[7]) + int(h[9]) // 2) for h in hits]
        return max((h for h in hits if h[1] < 700), default=None)

    def wait(*words):  # a busy emulator can take a while to draw the page
        end = time.time() + 40
        while time.time() < end:
            for w in words:
                if at := find(w):
                    return at
            time.sleep(1)
    if swipe:
        at = wait("ACCOUNTS", "CLIPS")
        assert at, "the tabs never appeared"
        adb("shell", "input", "swipe", "900", str(at[1]), "60", str(at[1]), "200")
        adb("shell", "input", "swipe", "900", str(at[1]), "60", str(at[1]), "200")
        time.sleep(1)
    at = wait(text.upper())
    assert at, f"no '{text}' on screen"
    adb("shell", "input", "tap", *map(str, at))
    time.sleep(2)


def compare_timing(start, phone):
    """Word times from the phone against the transcriber the Windows app uses (which itself runs about 0.2 s early on real speech)."""
    import difflib
    import numpy as np
    from faster_whisper import WhisperModel
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", video, "-ac", "1", "-ar", "16000", "-f", "f32le", "-"], capture_output=True, check=True).stdout
    segs, _ = WhisperModel("base.en", device="cpu", compute_type="int8").transcribe(np.frombuffer(pcm, np.float32), language="en", word_timestamps=True, vad_filter=True, beam_size=1)
    pc = [(re.sub(r"\W", "", w.word.lower()), w.start) for s in segs for w in s.words]
    ph = [(re.sub(r"\W", "", w["w"].lower()), w["s"]) for w in phone]
    m = difflib.SequenceMatcher(None, [w for w, _ in pc], [w for w, _ in ph], autojunk=False)
    diff = sorted(ph[b.b + i][1] - pc[b.a + i][1] for b in m.get_matching_blocks() for i in range(b.size))
    if not diff:
        raise AssertionError("no matching words")
    n = len(diff)
    print(f"caption timing vs PC, {n} words of {len(ph)}: median {diff[n // 2]:+.2f}s, middle 80% {diff[n // 10]:+.2f}..{diff[n * 9 // 10]:+.2f}s, worst {diff[0]:+.2f}/{diff[-1]:+.2f}s", flush=True)
    print("   phone:", " ".join(f"{w['w']}@{w['s']}" for w in phone[:25]))
    print("   pc:   ", " ".join(f"{w}@{t:.2f}" for w, t in pc if phone[0]["s"] - 0.5 <= t <= phone[min(24, len(phone) - 1)]["s"] + 0.5))


def run():
    global key
    adb("install", "-g", apk)
    adb("forward", "tcp:5050", "tcp:5050")
    t0 = time.time()
    adb("shell", "am", "start", "-W", "-n", f"{PKG}/.MainActivity")
    for _ in range(120):
        time.sleep(2)
        key = adb("shell", "run-as", PKG, "cat", "files/key", check=False).strip()
        try:
            st = call("/api/state")
            break
        except Exception as e:
            last = e
    else:
        raise AssertionError(f"never started: {last}")
    print(f"started in {time.time() - t0:.0f}s, version {st['version']}, captions {st['can_caption']}")
    assert st["can_caption"], "ffmpeg can't draw captions"
    for bad in ("", "wrong"):
        good, key = key, bad
        try:
            call("/api/state")
            raise AssertionError("another app could use the engine")
        except urllib.error.HTTPError as e:
            assert e.code == 403
        finally:
            key = good
    time.sleep(6)
    shot("1-start")

    # a link shared from another app lands in the box
    adb("shell", "am", "start", "-n", f"{PKG}/.MainActivity", "-a", "android.intent.action.SEND", "-t", "text/plain",
        "--es", "android.intent.extra.TEXT", "'Watch this https://youtu.be/dQw4w9WgXcQ'")
    time.sleep(3)
    shot("2-shared-link")

    up = call("/api/upload?name=test.mp4", data=Path(video).read_bytes())
    camp = st["campaigns"][0]["id"]
    call("/api/settings", {"settings": {"whisper_model": "tiny"}, "campaign": camp})
    call("/api/jobs", {"urls": [up["path"]], "campaign": camp, "settings": {"clips_per_video": 2, "min_len": 15, "max_len": 30, "layout": "auto"}})
    t0, seen, killed = time.time(), [], False
    while True:
        j = call("/api/state")["jobs"][-1]
        if not seen or seen[-1] != j["message"]:
            seen.append(j["message"])
            print(f"{time.time() - t0:5.0f}s {j['message']}", flush=True)
            if "Rendering clip 1" in j["message"] and not killed:
                # the window's process is closed (as Google Play services updates do): the engine must carry on
                pid = lambda n: adb("shell", "pidof", n, check=False).strip()  # noqa: E731
                eng, win = pid(PKG + ":engine"), pid(PKG)
                adb("shell", "run-as", PKG, "kill", "-9", win)
                time.sleep(2)
                assert eng and pid(PKG + ":engine") == eng, "the engine stopped with the window"
                killed = True
                print("window closed, engine still running")
                adb("shell", "input", "keyevent", "HOME")  # work must go on in the background
                adb("shell", "cmd", "statusbar", "expand-notifications")
                time.sleep(2)
                shot("3-notification")
                adb("shell", "cmd", "statusbar", "collapse")
        if j["status"] not in ("queued", "running"):
            break
        assert time.time() - t0 < 2000, "took too long"
        time.sleep(1)
    assert j["status"] == "done", j["message"]

    clips = call("/api/state")["clips"]
    (out / "clips.json").write_text(json.dumps(clips, indent=1))
    assert clips, "no clips"
    for f in adb("shell", f"run-as {PKG} find files -name db.json").splitlines():
        print("saved data:", f)
    raw = adb("shell", f"run-as {PKG} cat 'files/ClipEngine data/db.json'")
    assert raw.startswith("{"), repr(raw[:300])
    db = json.loads(raw)
    (out / "words.json").write_text(json.dumps(db["clips"][0]["words"]))
    for k, c in enumerate(clips):
        f = out / f"clip{k + 1}.mp4"
        f.write_bytes(call("/clips/" + urllib.request.quote(c["file"]), raw=True))
        info = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(f)],
                                         capture_output=True, text=True, check=True).stdout)
        v = next(s for s in info["streams"] if s["codec_type"] == "video")
        d = float(info["format"]["duration"])
        print(k + 1, v["width"], v["height"], f"{d:.1f}s", c["layout"], "faces", c["faces_found"], "|", c["hook"], "|", c["text"][:120])
        assert (v["width"], v["height"]) == (1080, 1920) and 10 < d < 35
        assert any(s["codec_type"] == "audio" for s in info["streams"])
        assert c["faces_found"] > 5, "no faces found"
        assert c["captions"] and len(c["text"].split()) > 15
        for t in (1.5, d / 2):
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", str(t), "-i", str(f), "-frames:v", "1", str(out / f"clip{k + 1}-{t:.0f}s.png")], check=True)
        # read the burned-in captions back off the video and compare them with what was said
        said = set(re.findall(r"[a-z]{4,}", c["text"].lower()))
        read = set()
        for t in range(2, int(d) - 1, 2):
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", str(t), "-i", str(f), "-frames:v", "1", "-vf",
                            "crop=1080:420:0:1080,format=gray,lutyuv=y=if(gt(val\\,215)\\,0\\,255)", "cap.png"], check=True)
            o = subprocess.run(["tesseract", "cap.png", "-", "--psm", "6"], capture_output=True, text=True).stdout.lower()
            read |= set(re.findall(r"[a-z]{4,}", o))
        print("   caption words read off the video:", sorted(read & said))
        assert len(read & said) >= 3, f"captions not visible: {read}"

    compare_timing(clips[0]["start"], db["clips"][0]["words"])
    adb("shell", "am", "start", "-n", f"{PKG}/.MainActivity")
    time.sleep(3)
    call("/api/phone/save", {"id": clips[0]["id"]})
    saved = adb("shell", "ls", "-la", "'/sdcard/Movies/Clip Engine'")
    print(saved)
    assert ".mp4" in saved
    tap("Clips")
    shot("4-clips")
    call("/api/phone/share", {"id": clips[0]["id"]})
    time.sleep(4)
    shot("5-share")
    adb("shell", "input", "keyevent", "BACK")
    time.sleep(1)
    tap("Settings", swipe=True)
    shot("6-settings")

    call("/api/jobs", {"urls": [up["path"]], "campaign": camp, "settings": {"clips_per_video": 1, "min_len": 15, "max_len": 30}})
    time.sleep(6)
    adb("shell", "run-as", PKG, "kill", "-9", adb("shell", "pidof", PKG + ":engine").strip())
    time.sleep(3)
    adb("shell", "am", "start", "-n", f"{PKG}/.MainActivity")
    for _ in range(200):
        time.sleep(2)
        try:
            j = call("/api/state")["jobs"][-1]
        except OSError:
            continue
        if j["status"] not in ("queued", "running"):
            break
    print("engine killed mid-job ->", j["status"], j["message"], "| resumed:", j.get("resumed"))
    assert j["status"] == "done" and j.get("resumed")

    call("/api/kit/generate", {"campaign": camp, "seed": 3})  # pictures, one from a clip's face
    imgs = call("/api/kit?campaign=" + camp)["images"]
    print("kit pictures:", len(imgs))
    # Nice to know, not required: YouTube often refuses data-centre addresses like this one
    for u in ("https://www.youtube.com/watch?v=jNQXAC9IVRw", "https://github.com/intel-iot-devkit/sample-videos/raw/master/face-demographics-walking.mp4"):
        call("/api/jobs", {"urls": [u], "campaign": camp, "settings": {"clips_per_video": 1, "min_len": 10, "max_len": 20}})
        for _ in range(240):
            time.sleep(2)
            j = call("/api/state")["jobs"][-1]
            if j["status"] not in ("queued", "running"):
                break
        print("link:", u, "->", j["status"], j["message"])


try:
    run()
    print("PASSED")
finally:
    try:
        shot("last")
    except Exception as e:
        print(e)
    log = adb("logcat", "-b", "all", "-d", check=False)
    (out / "logcat.txt").write_text(log)
    for line in [x for x in log.splitlines() if re.search(r"python\.std|ClipEngine|AndroidRuntime|Fatal signal|F DEBUG|lowmemorykiller|am_kill|(ActivityManager|ActivityTaskManager|Zygote|libprocessgroup).*(clipengine|died|Killing|ANR)|WIN DEATH", x)
                 and " 200 -" not in x][-220:]:
        print(line)
