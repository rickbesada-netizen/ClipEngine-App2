"""Runs Clip Engine on an Android phone: the same server, page and clip-picking as Windows, with the PC-only parts
(faster-whisper, OpenCV, RapidOCR, browser cookies, Explorer) swapped for ones that work on a phone."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import wave
import zipfile
from pathlib import Path

from au.clipengine.app import Phone  # the Java side
from java import jarray, jbyte

FILES = Path(str(Phone.filesDir()))
NATIVE = Path(str(Phone.nativeDir()))
BIN, LIBS, MODELS = FILES / "bin", FILES / "ffmpeg-libs", FILES / "models"
S = P = None  # server and pipeline, once loaded


# ---------------------------------------------------------------- getting the tools ready
def link(name: str, target: Path):
    p = BIN / name
    if p.is_symlink() or p.exists():
        if os.path.realpath(p) == str(target):
            return
        p.unlink()
    p.symlink_to(target)


def unpack_ffmpeg():
    """ffmpeg's libraries ship as one zip. Unpack them once per app version (links inside the zip stay links)."""
    src = NATIVE / "libffmpeg.zip.so"
    mark = LIBS / "done"
    want = f"{src.stat().st_size}"
    if mark.exists() and mark.read_text() == want:
        return
    shutil.rmtree(LIBS, ignore_errors=True)
    LIBS.mkdir(parents=True)
    root = LIBS.resolve()
    with zipfile.ZipFile(src) as z:
        for i in z.infolist():
            dst = LIBS / i.filename
            if i.is_dir() or root not in dst.resolve().parents:
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            if stat.S_ISLNK(i.external_attr >> 16):
                dst.symlink_to(z.read(i).decode())
            else:
                with z.open(i) as f, open(dst, "wb") as o:
                    shutil.copyfileobj(f, o)
    mark.write_text(want)


def setup():
    for d in (BIN, MODELS):
        d.mkdir(parents=True, exist_ok=True)
    unpack_ffmpeg()
    link("ffmpeg", NATIVE / "libffmpeg.so")
    if (NATIVE / "libffprobe.so").exists():
        link("ffprobe", NATIVE / "libffprobe.so")
    link("qjs", NATIVE / "libqjs.so")
    fc = FILES / "fonts.conf"
    fc.write_text('<?xml version="1.0"?><fontconfig><dir>/system/fonts</dir><cachedir>%s/fontcache</cachedir></fontconfig>' % Phone.cacheDir())
    libdirs = sorted({str(f.parent) for f in LIBS.rglob("*.so*")}, key=len)
    os.environ.update(
        CLIP_ENGINE_DATA=str(FILES / "ClipEngine data"), CLIP_ENGINE_NO_BROWSER="1", CLIP_ENGINE_NO_TRAY="1",
        PATH=f"{BIN}{os.pathsep}{os.environ.get('PATH', '')}", LD_LIBRARY_PATH=os.pathsep.join([*libdirs, str(NATIVE)]), FONTCONFIG_FILE=str(fc),
        XDG_CACHE_HOME=str(Phone.cacheDir()))


# ---------------------------------------------------------------- keeping the downloader current
YTDLP = FILES / "yt-dlp"


def _pypi(name: str, version: str = "") -> dict:
    with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{version + '/' if version else ''}json", timeout=20) as r:
        return json.load(r)


def _wheel(info: dict, dest: Path):
    w = next(u for u in info["urls"] if u["filename"].endswith("-none-any.whl"))
    with urllib.request.urlopen(w["url"], timeout=60) as r:
        data = r.read()
    if hashlib.sha256(data).hexdigest() != w["digests"]["sha256"]:
        raise RuntimeError(f"{w['filename']} arrived damaged")
    zipfile.ZipFile(io.BytesIO(data)).extractall(dest)


def update_ytdlp():
    """YouTube changes often and breaks old downloaders. Once a day, fetch the newest yt-dlp from PyPI, for the next start."""
    try:
        time.sleep(20)
        cur = YTDLP / "current"
        if cur.exists() and time.time() - cur.stat().st_mtime < 86400:
            return
        import yt_dlp.version
        info = _pypi("yt-dlp")
        new = info["info"]["version"]
        have = cur.read_text() if cur.exists() else ""
        if new != have and tuple(map(int, new.split(".")[:3])) > tuple(map(int, yt_dlp.version.__version__.split(".")[:3])):
            dest = YTDLP / new
            shutil.rmtree(dest, ignore_errors=True)
            _wheel(info, dest)
            ejs = next((m.group(1) for r in info["info"]["requires_dist"] or []
                        if (m := re.match(r"yt-dlp-ejs==([\w.]+)", r.replace(" ", "")))), None)
            if ejs:
                _wheel(_pypi("yt-dlp-ejs", ejs), dest)
            for old in YTDLP.iterdir():
                if old.is_dir() and old.name not in (new, have):
                    shutil.rmtree(old, ignore_errors=True)
            have = new
        YTDLP.mkdir(exist_ok=True)
        cur.write_text(have)
    except Exception as e:  # noqa: BLE001  offline: try again next time
        print("yt-dlp update:", e, flush=True)


def use_newest_ytdlp():
    cur = YTDLP / "current"
    if cur.exists() and cur.read_text() and (YTDLP / cur.read_text() / "yt_dlp").is_dir():
        sys.path.insert(0, str(YTDLP / cur.read_text()))


# ---------------------------------------------------------------- transcription (whisper.cpp)
MODEL_FILES = {"tiny": "ggml-tiny.en-q5_1.bin", "base": "ggml-base.en-q5_1.bin", "small": "ggml-small.en-q5_1.bin"}


def whisper_exe() -> str:
    fast = NATIVE / "libwhisperfast.so"
    try:
        cpu = Path("/proc/cpuinfo").read_text()
    except OSError:
        cpu = ""
    # every core has to support the faster instructions, not just the big ones
    rows = [r.split() for r in cpu.splitlines() if r.startswith("Features")]
    if fast.exists() and rows and all({"asimddp", "asimdhp", "fphp"} <= set(r) for r in rows):
        return str(fast)
    return str(NATIVE / "libwhisper.so")


def model_file(name: str, progress) -> Path:
    fn = MODEL_FILES.get(name, MODEL_FILES["small"])
    f = MODELS / fn
    if f.exists():
        return f
    tmp = f.with_suffix(".part")
    try:
        with urllib.request.urlopen(f"https://huggingface.co/ggerganov/whisper.cpp/resolve/main/{fn}", timeout=30) as r, open(tmp, "wb") as o:
            total, got = int(r.headers.get("content-length") or 0), 0
            while chunk := r.read(1 << 18):
                o.write(chunk)
                got += len(chunk)
                progress(f"First time only: downloading the speech model ({got / max(1, total) * 100:.0f}% of {total / 1e6:.0f} MB)", 0.3)
        if total and got != total:
            raise OSError("the download was cut off")
    except OSError as e:
        raise RuntimeError(f"Couldn't download the speech model. Check your internet connection and press Retry. ({str(e)[:120]})") from e
    tmp.replace(f)
    return f


def words_from(tokens: list, offset: float, end: float = 0.0) -> list[dict]:
    """whisper.cpp gives pieces of words; join them. A piece that starts with a space starts a new word.
    t_dtw is where the model was listening when it wrote the piece. Checked against a forced aligner on 332 words of real
    speeches: 0.08 s late on the middle word, so times are moved 0.1 s earlier (then 0.08 s off on average; plain times 0.39 s)."""
    out: list[dict] = []
    for t in tokens:
        txt = t.get("text", "")
        if not txt or txt.startswith("[_"):
            continue
        dtw = t.get("t_dtw", -1)
        a, b = (max(0.0, dtw / 100 - 0.1) if dtw >= 0 else t["offsets"]["from"] / 1000) + offset, t["offsets"]["to"] / 1000 + offset
        if out and not txt.startswith(" "):
            out[-1]["w"] += txt
            out[-1]["e"] = max(out[-1]["e"], b)
        else:
            out.append({"s": a, "e": max(a, b), "w": txt.strip()})
    out = [w for w in out if re.search(r"\w", w["w"])]
    for w, nxt in zip(out, out[1:]):
        nxt["s"] = max(nxt["s"], w["s"])
        # a word lasts until the next one, but not through a pause
        w["e"] = max(w["s"] + 0.05, min(nxt["s"], w["s"] + 0.25 + 0.09 * len(w["w"])))
    if out:
        w = out[-1]
        w["e"] = max(w["s"] + 0.05, min(w["s"] + 0.25 + 0.09 * len(w["w"]), end or w["e"]))
    return [{"s": round(w["s"], 2), "e": round(w["e"], 2), "w": w["w"]} for w in out]


def parse(js: dict, offset: float) -> list[dict]:
    segs = []
    for s in js.get("transcription", []):
        text = re.sub(r"\s*(\[[^\]]*\]|\([^)]*\)|\*[^*]*\*|♪+)\s*", " ", s["text"]).strip()  # [Music], (laughs)
        if not re.search(r"\w", text):
            continue
        a, b = s["offsets"]["from"] / 1000 + offset, s["offsets"]["to"] / 1000 + offset
        ws = words_from(s.get("tokens", []), offset, b)
        segs.append({"start": round(min(a, ws[0]["s"]) if ws else a, 2), "end": round(b, 2), "text": text, "words": ws})
    return segs


def transcribe(wav: Path, model_name: str, windows, progress, cancel) -> list[dict]:
    """Same result as pipeline.transcribe: segments with word times, in source time."""
    model = model_file(model_name, progress)
    exe, threads = whisper_exe(), str(max(2, min(6, (os.cpu_count() or 4) - 2)))
    segs: list[dict] = []
    with wave.open(str(wav)) as w:
        sr, n = w.getframerate(), w.getnframes()
        spans = [(a, min(b, n / sr)) for a, b in windows] if windows else [(0.0, n / sr)]
        total, done = max(1.0, sum(b - a for a, b in spans)), 0.0
        for k, (a, b) in enumerate(spans):
            if b - a < 0.5:
                continue
            part, out = P.WORK_DIR / f"{wav.stem}-{k}.wav", P.WORK_DIR / f"{wav.stem}-{k}-words"
            w.setpos(int(a * sr))
            with wave.open(str(part), "wb") as o:
                o.setnchannels(1); o.setsampwidth(2); o.setframerate(sr)
                left = int((b - a) * sr)
                while left > 0 and (buf := w.readframes(min(left, sr * 60))):
                    o.writeframes(buf)
                    left -= sr * 60
            seen = {"pct": 0, "log": []}
            p = subprocess.Popen([exe, "-m", str(model), "-f", str(part), "-l", "en", "-t", threads, "-bs", "1", "-bo", "1", "-sns",
                                  "-dtw", model.name.split("-")[1], "-nfa",
                                  "-ojf", "-of", str(out), "-pp", "-np"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                 text=True, errors="replace")

            def read(pipe=p.stderr, seen=seen):
                for line in pipe:
                    if m := re.search(r"progress =\s*(\d+)%", line):
                        seen["pct"] = int(m.group(1))
                    else:
                        seen["log"] = (seen["log"] + [line.strip()])[-4:]
            t = threading.Thread(target=read, daemon=True)
            t.start()
            try:
                while p.poll() is None:
                    time.sleep(0.5)
                    frac = min(1.0, (done + (b - a) * seen["pct"] / 100) / total)
                    progress(f"Transcribing {frac * 100:.0f}%", 0.3 + 0.4 * frac)  # raises Cancelled when Stop is pressed
                    if cancel():
                        raise P.Cancelled()
                t.join(5)
                js = Path(f"{out}.json")
                if p.returncode or not js.exists():
                    raise RuntimeError("Transcription failed on this phone: " + (" ".join(seen["log"])[-200:] or f"code {p.returncode}")
                                       + ". If it keeps happening, choose the smaller speech model in Settings.")
                segs += parse(json.loads(js.read_text(encoding="utf-8", errors="replace")), a)
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait()
                part.unlink(missing_ok=True)
                Path(f"{out}.json").unlink(missing_ok=True)
            done += b - a
    segs.sort(key=lambda s: s["start"])
    return segs


# ---------------------------------------------------------------- faces and reading briefs
def face_in(rgba: bytes, w: int, h: int):
    f = Phone.face(jarray(jbyte)(rgba), w, h)
    return tuple(float(x) for x in f) if len(f) == 4 else None


def analyse_faces(src: Path, a: float, b: float, w: int, h: int):
    """Same result as pipeline.analyse_faces: (t, cx, cy, fw, fh) of the largest face, twice a second."""
    W, H = 640, max(2, P.even(640 * h / w))
    p = subprocess.Popen([P.FFMPEG, "-v", "error", "-ss", f"{a:.2f}", "-i", str(src), "-t", f"{b - a:.2f}", "-an", "-vf",
                          f"fps=2,scale={W}:{H},format=rgba", "-f", "rawvideo", "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    out, i = [], 0
    try:
        while len(buf := p.stdout.read(W * H * 4)) == W * H * 4:
            if f := face_in(buf, W, H):
                x, y, fw, fh = f
                out.append((a + i * 0.5, min(1.0, max(0.0, (x + fw / 2) / W)), min(1.0, max(0.0, (y + fh / 2) / H)), fw / W, fh / H))
            i += 1
    finally:
        p.stdout.close()
        p.kill()
        p.wait()
    return out


def ocr_image(img) -> str:
    b = io.BytesIO()
    img.convert("RGB").save(b, "PNG")
    return str(Phone.ocr(jarray(jbyte)(b.getvalue())))


def text_from_pdf(data: bytes, progress=None) -> str:
    from pypdf import PdfReader
    f = P.WORK_DIR / f"brief-{secrets.token_hex(4)}.pdf"
    f.write_bytes(data)
    try:
        parts, pages = [], PdfReader(io.BytesIO(data)).pages
        for i, page in enumerate(pages):
            t = page.extract_text() or ""
            if len(t.strip()) < 40:  # a scanned page
                if progress:
                    progress(f"Reading page {i + 1} of {len(pages)} (scanned)")
                t = str(Phone.ocrPdfPage(str(f), i))
            for link_ in page.get("/Annots") or []:
                uri = ((link_.get_object().get("/A") or {}).get("/URI"))
                if uri and str(uri) not in t:
                    t += "\n" + str(uri)
            parts.append(t)
        return "\n".join(parts)
    finally:
        f.unlink(missing_ok=True)


def text_from_docx(data: bytes) -> str:
    import xml.etree.ElementTree as ET
    W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        body = ET.fromstring(z.read("word/document.xml"))
        rels = ET.fromstring(z.read("word/_rels/document.xml.rels")) if "word/_rels/document.xml.rels" in z.namelist() else []
    out = ["".join(t.text or "" if t.tag == W + "t" else "\t" if t.tag == W + "tab" else "" for t in p.iter()) for p in body.iter(W + "p")]
    out += [r.get("Target") for r in rels if (r.get("Type") or "").endswith("/hyperlink")]
    return "\n".join(out)


# ---------------------------------------------------------------- wiring it into the app
SITES = ("instagram.com", "youtube.com", "tiktok.com", "kick.com")


def cookie_files() -> list[Path]:
    return [f for s in SITES if (f := FILES / f"cookies-{s}.txt").exists()]


def patch():
    import campaign_import as CI
    P.transcribe, P.analyse_faces = transcribe, analyse_faces
    P.AUTO_BROWSERS = []  # other browsers' sign-ins can't be read on Android; see SignInActivity
    CI.ocr_image, CI.text_from_pdf, CI.text_from_docx = ocr_image, text_from_pdf, text_from_docx
    base_opts = P.ydl_opts

    def ydl_opts(settings, extra=None):
        o = base_opts({**settings, "cookies_browser": "none"}, extra)
        o["js_runtimes"] = {"quickjs": {"path": str(BIN / "qjs")}}
        jars = cookie_files()
        if jars and "cookiefile" not in o:
            allc = FILES / "cookies-all.txt"
            allc.write_text("# Netscape HTTP Cookie File\n" + "".join(j.read_text().split("\n", 1)[1] for j in jars))
            o["cookiefile"] = str(allc)
        return o
    P.ydl_opts = ydl_opts

    base_error = S.friendly_error

    def friendly_error(e):
        low = str(e).lower()
        if "no space left" in low:
            return "Your phone is full. Free some space (Settings, Delete downloaded source videos), then press Retry."
        if "sign in to confirm" in low or "not a bot" in low:
            return ("YouTube wants proof you're a person. Try switching between Wi-Fi and mobile data, then press Retry. "
                    "Or save the video to your phone another way and add the file.")
        t = base_error(e)
        if "Firefox" in t:
            return "This site only lets signed-in people download. Open Settings, Sign-in for downloads, sign in there, then press Retry."
        return t
    S.friendly_error = friendly_error

    def open_path(folder: Path):  # an upload batch: put its videos in the gallery
        for f in sorted(Path(folder).glob("*.mp4")):
            Phone.saveVideo(str(f), f.name, "Clip Engine/" + re.sub(r"[^\w .-]", "", folder.name))
    S.open_path = open_path


def routes(key: str):
    from flask import jsonify, request
    app = S.APP
    here = Path(__file__).parent

    @app.before_request
    def only_this_app():
        # Other apps and websites on the phone can reach this port. Only our own window has the key;
        # the sign-in pages Google and Meta send the browser back to check their own one-time code.
        if request.path.startswith("/oauth/") or secrets.compare_digest(request.cookies.get("ce_key", ""), key):
            return None
        return jsonify(error="Open Clip Engine from its icon."), 403

    def index():
        page = (P.APP_DIR / "static" / "index.html").read_text(encoding="utf-8")
        css, js = ((here / "phone_ui" / n).read_text(encoding="utf-8") for n in ("phone.css", "phone.js"))
        page = page.replace("</head>", f"<style>{css}</style></head>", 1)
        i = page.rindex("</body>")
        return page[:i] + f"<script>{js}</script>" + page[i:]
    app.view_functions["index"] = index

    def the_clip():
        c = S.clip_by_id((request.get_json(force=True) or {}).get("id"))
        return c if c and S.clip_path(c).exists() else None

    @app.post("/api/phone/share")
    def phone_share():
        if not (c := the_clip()):
            return jsonify(error="That clip's video isn't on this phone."), 404
        camp = S.campaign_by_id(c["campaign"])
        with S.LOCK:  # lets the channel watcher recognise the Short once it's up
            c.setdefault("yt_title", S.yt_title(c, camp))
            c.setdefault("yt_batch", "phone")
        S.save_db()
        Phone.share(str(S.clip_path(c)), c.get("caption") or "")
        return jsonify(ok=True)

    @app.post("/api/phone/save")
    def phone_save():
        if not (c := the_clip()):
            return jsonify(error="That clip's video isn't on this phone."), 404
        Phone.saveVideo(str(S.clip_path(c)), S.clip_path(c).name, "Clip Engine")
        return jsonify(ok=True)

    @app.post("/api/phone/copy")
    def phone_copy():
        Phone.copy(str((request.get_json(force=True) or {}).get("text", "")))
        return jsonify(ok=True)

    @app.post("/api/phone/signin")
    def phone_signin():
        site = (request.get_json(force=True) or {}).get("site")
        if site not in SITES:
            return jsonify(error="Unknown site"), 400
        Phone.signIn(site)
        return jsonify(ok=True)


def check_ffmpeg():
    """Puts what ffmpeg can and can't do in the log, so a broken build explains itself."""
    r = subprocess.run([P.FFMPEG, "-hide_banner", "-version"], capture_output=True, text=True, errors="replace")
    print("ffmpeg code", r.returncode, (r.stdout + r.stderr)[:1500], flush=True)
    for kind, want in (("-filters", ("ass", "loudnorm", "boxblur", "overlay", "eq")), ("-encoders", ("libx264", "aac"))):
        t = subprocess.run([P.FFMPEG, "-hide_banner", kind], capture_output=True, text=True, errors="replace").stdout
        print("ffmpeg", kind, len(t.splitlines()), "missing:", [w for w in want if not re.search(rf"\s{w}\s", t)], flush=True)


def resume_jobs():
    """If Android closed the engine in the middle of a video, carry on with it (once, in case that video is the cause)."""
    for j in S.DB["jobs"]:
        if j["status"] == "stopped" and "app closed" in j.get("message", "") and not j.get("resumed"):
            j.update(status="queued", progress=0, message="Carrying on after a restart", resumed=True)
            S.QUEUE.append(j["id"])
    if S.QUEUE:
        S.WAKE.set()


def status() -> str:
    """'busy|percent|message' for the notification."""
    if S is None or not hasattr(S, "DB"):
        return "0|0|Ready"
    jobs = S.DB["jobs"]
    run = next((j for j in jobs if j["status"] in ("running", "cancelling")), None)
    if run:
        return f"1|{int((run.get('progress') or 0) * 100)}|{run.get('message') or 'Working'}"
    if S._update_busy():
        return "1|0|Working"
    last = max(jobs, key=lambda j: j.get("finished", 0), default={})
    return f"0|0|{last.get('message', 'Ready')}"


def main():
    global S, P
    setup()
    use_newest_ytdlp()
    import pipeline
    P = pipeline
    import server
    S = server
    patch()
    kf = FILES / "key"  # kept, so an open window still works if the engine restarts
    key = kf.read_text() if kf.exists() else ""
    if len(key) < 30:
        key = secrets.token_urlsafe(24)
        kf.write_text(key)
    routes(key)
    port = S.PORT
    while not S._port_free(port) and port < S.PORT + 10:
        port += 1
    S.RUN_PORT = port
    if S.DB["settings"].get("whisper_model") not in MODEL_FILES:
        S.DB["settings"]["whisper_model"] = "base"
    resume_jobs()
    S.start_engine()
    threading.Thread(target=update_ytdlp, daemon=True).start()
    from werkzeug.serving import make_server
    srv = make_server("127.0.0.1", port, S.APP, threaded=True)
    tmp = FILES / "ready.tmp"
    tmp.write_text(f"http://127.0.0.1:{port}\n{key}")
    tmp.replace(FILES / "ready")
    print(f"Clip Engine {S.APP_VERSION} is running; captions {P.CAN_CAPTION}; whisper {whisper_exe()}", flush=True)
    if not P.CAN_CAPTION:
        check_ffmpeg()
        print("libs", sorted(f.name for f in LIBS.rglob("*.so*"))[:200], flush=True)
    srv.serve_forever()
