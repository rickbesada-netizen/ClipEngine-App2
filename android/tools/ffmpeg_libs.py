"""Collects ffmpeg for Android with exactly the libraries it needs, and fails if any are missing.
The programs and libraries come from youtubedl-android (Termux builds) on Maven Central.
Usage: ffmpeg_libs.py <abi> <output jniLibs folder>"""
import io
import re
import stat
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

abi, out = sys.argv[1], Path(sys.argv[2]) / sys.argv[1]
out.mkdir(parents=True, exist_ok=True)
BASE = "https://repo1.maven.org/maven2/io/github/junkfood02/youtubedl-android/"
# part of Android itself
SYSTEM = {"libc.so", "libm.so", "libdl.so", "liblog.so", "libandroid.so", "libmediandk.so", "libOpenSLES.so", "libEGL.so", "libGLESv2.so",
          "libGLESv3.so", "libvulkan.so", "libjnigraphics.so", "libz.so", "libcamera2ndk.so", "libaaudio.so"}


def get(url):
    with urllib.request.urlopen(url, timeout=120) as r:
        return r.read()


version = sys.argv[3] if len(sys.argv) > 3 else re.search(r"<release>([^<]+)", get(BASE + "ffmpeg/maven-metadata.xml").decode()).group(1)
print("youtubedl-android", version)
aar = {n: zipfile.ZipFile(io.BytesIO(get(f"{BASE}{n}/{version}/{n}-{version}.aar"))) for n in ("ffmpeg", "library")}
for n, z in aar.items():
    print(n, [x for x in z.namelist() if f"/{abi}/" in x and x.endswith(".so")])

libs, links = {}, {}  # name -> bytes, name -> target name
for n in ("ffmpeg", "library"):
    for inner in [x for x in aar[n].namelist() if f"/{abi}/" in x and x.endswith(".zip.so")]:
        z = zipfile.ZipFile(io.BytesIO(aar[n].read(inner)))
        for i in z.infolist():
            name = i.filename.rsplit("/", 1)[-1]
            if ".so" not in name or "/python" in i.filename or name in libs or name in links:
                continue
            if stat.S_ISLNK(i.external_attr >> 16):
                links[name] = z.read(i).decode().rsplit("/", 1)[-1]
            else:
                libs[name] = z.read(i)


def needed(data):
    with tempfile.NamedTemporaryFile() as f:
        f.write(data)
        f.flush()
        t = subprocess.run(["readelf", "-dW", f.name], capture_output=True, text=True, check=True).stdout
    return re.findall(r"\(NEEDED\).*?\[([^\]]+)\]", t)


todo, take, missing = [], {}, {}
for prog in ("libffmpeg.so", "libffprobe.so"):
    data = aar["ffmpeg"].read(f"jni/{abi}/{prog}")
    (out / prog).write_bytes(data)
    todo += [(n, prog) for n in needed(data)]
while todo:
    name, by = todo.pop()
    if name in SYSTEM or name in take:
        continue
    real = name
    while real in links:
        real = links[real]
    if real not in libs:
        missing[name] = by
        continue
    take[name] = libs[real]
    todo += [(n, name) for n in needed(libs[real])]
if missing:
    sys.exit(f"MISSING libraries (needed by): {missing}")
with zipfile.ZipFile(out / "libffmpeg.zip.so", "w", zipfile.ZIP_DEFLATED) as z:
    for name, data in sorted(take.items()):
        z.writestr("lib/" + name, data)
print(f"{abi}: ffmpeg with {len(take)} libraries, {(out / 'libffmpeg.zip.so').stat().st_size / 1e6:.0f} MB:", " ".join(sorted(take)))
