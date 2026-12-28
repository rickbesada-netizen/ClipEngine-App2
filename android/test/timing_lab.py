"""Measures word times: whisper.cpp (plain and DTW) and faster-whisper against a forced aligner, on human speech."""
import json, re, subprocess, urllib.request
import numpy as np, torch, torchaudio
from faster_whisper import WhisperModel

UA = {"User-Agent": "clip-engine-timing-test/1.0 (github actions)"}
def fetch(u, f):
    with urllib.request.urlopen(urllib.request.Request(u, headers=UA), timeout=120) as r: open(f, "wb").write(r.read())
SRC = {"jfk": ("w/samples/jfk.wav", 0, 11),
       "bush": ("https://upload.wikimedia.org/wikipedia/commons/1/1f/George_W_Bush_Columbia_FINAL.ogg", 0, 60),
       "bush2": ("https://upload.wikimedia.org/wikipedia/commons/1/1f/George_W_Bush_Columbia_FINAL.ogg", 60, 60),
       "obama": ("https://upload.wikimedia.org/wikipedia/en/d/d4/En.henryfphillips.ogg", 0, 60)}
fetch("https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.en-q5_1.bin", "base.bin")
B = torchaudio.pipelines.WAV2VEC2_ASR_BASE_960H; W2 = B.get_model(); LAB = {c: i for i, c in enumerate(B.get_labels())}
FW = WhisperModel("base.en", device="cpu", compute_type="int8")
norm = lambda w: re.sub(r"[^A-Z']", "", w.upper())
def truth(pcm, words):
    with torch.inference_mode(): em = torch.log_softmax(W2(torch.tensor(pcm)[None])[0], -1)
    toks, idx = [], []
    for i, w in enumerate(words):
        if toks: toks.append(LAB["|"]); idx.append(-1)
        for c in norm(w): toks.append(LAB[c]); idx.append(i)
    a, _ = torchaudio.functional.forced_align(em, torch.tensor([toks]), blank=0)
    r = len(pcm) / em.shape[1] / 16000; st = {}; k = -1; prev = 0
    for f, t in enumerate(a[0].tolist()):
        if t != 0 and t != prev:
            k += 1
            if idx[k] >= 0: st.setdefault(idx[k], f * r)
        prev = t
    return st
for name, (u, ss, dur) in SRC.items():
    try:
        if u.startswith("http"): fetch(u, name + ".src"); u = name + ".src"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", str(ss), "-t", str(dur), "-i", u, "-ac", "1", "-ar", "16000", name + ".wav"], check=True)
        pcm = np.frombuffer(open(name + ".wav", "rb").read()[44:], np.int16).astype(np.float32) / 32768
        subprocess.run(["w/b/bin/whisper-cli", "-m", "base.bin", "-f", name + ".wav", "-l", "en", "-bs", "1", "-bo", "1", "-sns", "-dtw", "base.en", "-nfa", "-ojf", "-of", name, "-np"], check=True, stdout=subprocess.DEVNULL)
        js = json.loads(open(name + ".json", encoding="utf-8", errors="replace").read()); ws = []
        for s in js["transcription"]:
            for t in s["tokens"]:
                x = t["text"]
                if not x or x.startswith("[_"): continue
                o = [t["offsets"]["from"] / 1000, t["offsets"]["to"] / 1000, t["t_dtw"] / 100]
                if ws and not x.startswith(" "): ws[-1][0] += x; ws[-1][1].append(o)
                else: ws.append([x.strip(), [o]])
        ws = [w for w in ws if norm(w[0]) and not re.search(r"\d", w[0])]
        tr = truth(pcm, [w[0] for w in ws])
        rms = [round(float(np.sqrt(np.mean(pcm[i:i + 320] ** 2))), 4) for i in range(0, len(pcm) - 320, 320)]
        segs, _ = FW.transcribe(pcm, language="en", word_timestamps=True, vad_filter=True, beam_size=1)
        fw = [(w.word.strip(), round(w.start, 2)) for s in segs for w in s.words]
        print("LAB", json.dumps({"n": name, "w": [[w[0], w[1], round(tr.get(i, -1), 3)] for i, w in enumerate(ws)], "fw": fw, "rms": rms}, separators=(",", ":")), flush=True)
    except Exception as e: print("FAILED", name, repr(e)[:300], flush=True)
