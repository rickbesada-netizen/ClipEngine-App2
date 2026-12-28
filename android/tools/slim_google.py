"""Repacks google-api-python-client without its hundreds of unused API descriptions (100 MB unpacked).
Clip Engine only uses YouTube. Usage: slim_google.py <downloaded wheel> <output folder>"""
import base64
import hashlib
import sys
import zipfile
from pathlib import Path

src, out = Path(sys.argv[1]), Path(sys.argv[2])
out.mkdir(parents=True, exist_ok=True)
DOCS = "googleapiclient/discovery_cache/documents/"
KEEP = {DOCS + "youtube.v3.json"}
info = "google_api_python_client-0.dist-info/"
rows = []
with zipfile.ZipFile(src) as zi, zipfile.ZipFile(out / "google_api_python_client-0-py3-none-any.whl", "w", zipfile.ZIP_DEFLATED) as zo:
    for n in zi.namelist():
        if n.endswith("/") or n.endswith("/RECORD") or (n.startswith(DOCS) and n not in KEEP):
            continue
        data = zi.read(n)
        if ".dist-info/" in n:
            n = info + n.split(".dist-info/", 1)[1]
            if n.endswith("/METADATA"):
                data = b"\n".join(b"Version: 0" if x.startswith(b"Version:") else x for x in data.split(b"\n"))
        zo.writestr(n, data)
        rows.append(f"{n},sha256={base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b'=').decode()},{len(data)}")
    zo.writestr(info + "RECORD", "\n".join(rows + [info + "RECORD,,"]) + "\n")
print("ok", len(rows), "files")
