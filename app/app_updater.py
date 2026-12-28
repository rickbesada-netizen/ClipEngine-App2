"""Safe GitHub release detection and one-click installer updates for ClipEngine.

Installed builds can update themselves without asking users to download an EXE.
Portable builds remain portable and are never silently replaced.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import urllib.request

RELEASE_API = "https://api.github.com/repos/rickbesada-netizen/ClipEngine-App2/releases/latest"
VERSION_PATTERN = re.compile(r"^v1\.1\.(\d+)$")
USER_AGENT = "ClipEngine-Windows-Updater"
CACHE_SECONDS = 1800


def installed_executable(executable=None, localappdata=None):
    exe = Path(executable or sys.executable).resolve()
    location = localappdata if localappdata is not None else os.environ.get("LOCALAPPDATA")
    if not location or exe.name.lower() != "clipengine.exe":
        return False
    return exe.parent == (Path(location).resolve() / "Programs" / "ClipEngine")


def parse_release(release, installed_build):
    """Only accept the repository's installer, with a higher build number."""
    m = VERSION_PATTERN.fullmatch(str(release.get("tag_name", "")))
    if not m:
        return None
    newer = int(m.group(1))
    if newer <= int(installed_build):
        return None
    def pick(name):
        for asset in release.get("assets", []):
            url = str(asset.get("browser_download_url", ""))
            required = ("/rickbesada-netizen/ClipEngine-App2/releases/download/"
                        + release["tag_name"] + "/" + name)
            if (asset.get("name") == name
                    and url.startswith("https://github.com")
                    and url.endswith(required)
                    and asset.get("state") == "uploaded"
                    and int(asset.get("size", 0)) > 1_000_000):
                digest = str(asset.get("digest", ""))
                if not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest):
                    return None
                return {"url": url, "sha256": digest[7:].lower(), "size": int(asset["size"])}
        return None
    setup = pick("ClipEngineSetup.exe")
    if not setup:
        return None
    out = {"build": newer, "version": release["tag_name"], **setup}
    portable = pick("ClipEngine.exe")
    if portable:
        out["portable"] = portable  # the stand-alone exe updates itself with this one
    return out


def latest_release(build):
    request = urllib.request.Request(RELEASE_API, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    with urllib.request.urlopen(request, timeout=12) as response:
        data = json.load(response)
    return parse_release(data, build)


def _is_windows():
    return os.name == "nt"


class UpdateService:
    def __init__(self, build, executable=None, localappdata=None):
        self.build = int(build) if str(build).isdigit() else -1
        self.executable = executable or sys.executable
        self.localappdata = localappdata
        self._lock = threading.RLock()
        self._release = None
        self._status = {"phase": "idle", "progress": 0, "error": ""}
        self._last_checked_at = 0
        self._worker = None

    def is_installed(self):
        return installed_executable(self.executable, self.localappdata)

    def is_portable(self):
        """The stand-alone ClipEngine.exe (not the installed one): it updates itself by swapping its own file."""
        exe = Path(self.executable)
        return (not self.is_installed() and bool(getattr(sys, "frozen", False))
                and exe.name.lower() == "clipengine.exe" and _is_windows())

    def can_update(self):
        return self.build >= 0 and (self.is_installed() or self.is_portable())

    def check(self, force=False):
        import time
        if not self.can_update():
            return {"installed": False, "available": False, "build": self.build}
        with self._lock:
            if not force and time.monotonic() - self._last_checked_at < CACHE_SECONDS:
                candidate = self._release
                return {"installed": True, "available": candidate is not None,
                        "build": self.build, "latest": candidate["build"] if candidate else self.build}
        candidate = latest_release(self.build)
        with self._lock:
            self._release = candidate
            self._last_checked_at = time.monotonic()
        return {"installed": True, "available": candidate is not None,
                "build": self.build, "latest": candidate["build"] if candidate else self.build}

    def status(self):
        with self._lock:
            return dict(self._status)

    def start(self):
        if not self.can_update():
            return {"ok": False, "error": "This copy of Clip Engine can't update itself"}
        with self._lock:
            if self._worker and self._worker.is_alive():
                return {"ok": False, "error": "Update already running"}
            candidate = self._release
            if not candidate:
                return {"ok": False, "error": "No newer release has been verified"}
            if not self.is_installed():
                if not candidate.get("portable"):
                    return {"ok": False, "error": "This release has no stand-alone exe"}
                candidate = {**candidate, **candidate["portable"], "mode": "portable"}
            self._status = {"phase": "downloading", "progress": 0, "error": ""}
            self._worker = threading.Thread(target=self._download_install,
                                             args=(dict(candidate),),
                                             name="clipengine-updater", daemon=True)
            self._worker.start()
        return {"ok": True, "message": "Downloading verified update"}

    def _set_status(self, **updates):
        with self._lock:
            self._status.update(updates)

    def _download_install(self, candidate):
        path = None
        try:
            portable = candidate.get("mode") == "portable"
            if portable:  # next to the running exe, so the swap is a quick rename on the same drive
                path = str(Path(self.executable).resolve().with_name("ClipEngine.update.exe"))
            else:
                fd, path = tempfile.mkstemp(prefix="ClipEngineSetup_", suffix=".exe")
                os.close(fd)
            hasher = hashlib.sha256()
            total = 0
            req = urllib.request.Request(candidate["url"], headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=60) as response, open(path, "wb") as output:
                while True:
                    block = response.read(1024 * 1024)
                    if not block:
                        break
                    total += len(block)
                    if total > candidate["size"]:
                        raise RuntimeError("Update exceeds published file size")
                    hasher.update(block)
                    output.write(block)
                    self._set_status(progress=min(100, int(total * 100 / candidate["size"])))
            if total != candidate["size"] or hasher.hexdigest() != candidate["sha256"]:
                raise RuntimeError("Downloaded setup file failed integrity verification")
            with open(path, "rb") as f:
                if f.read(2) != b"MZ":
                    raise RuntimeError("Downloaded installer is not a Windows executable")
            self._set_status(phase="installing", progress=100)
            if portable:
                self._swap_portable(path)
                return
            # A detached Windows helper waits until Inno Setup completes,
            # then reopens the installed app. The app exits to release its EXE.
            # No shell=True or caller-provided download path is used.
            setup = str(Path(path).resolve()).replace("'", "''")
            exe = str(Path(self.executable).resolve()).replace("'", "''")
            cmd = (
                "$ErrorActionPreference='Stop'; "
                "$p=Start-Process -FilePath '" + setup + "' "
                "-ArgumentList @('/VERYSILENT','/SUPPRESSMSGBOXES','/CLOSEAPPLICATIONS','/NORESTART') "
                "-Wait -PassThru; "
                "if($p.ExitCode -eq 0){$env:CLIP_ENGINE_NO_BROWSER='1'; Start-Process -FilePath '" + exe + "'}; "
                "Remove-Item -LiteralPath '" + setup + "' -Force -ErrorAction SilentlyContinue"
            )
            subprocess.Popen(["powershell.exe", "-NoProfile", "-NonInteractive",
                              "-ExecutionPolicy", "Bypass", "-Command", cmd],
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                             | getattr(subprocess, "DETACHED_PROCESS", 0),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
            threading.Timer(2.0, lambda: os._exit(0)).start()
        except Exception as error:
            self._set_status(phase="error", error=f"{type(error).__name__}: {error}")
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass


    def _swap_portable(self, new_path):
        """Waits for this copy to close, puts the new exe in its place (same folder, same data) and starts it.
        The open Clip Engine page reloads by itself, so no new browser tab opens."""
        exe = str(Path(self.executable).resolve()).replace("'", "''")
        new = str(Path(new_path).resolve()).replace("'", "''")
        old = str(Path(self.executable).resolve().with_name("ClipEngine.old.exe")).replace("'", "''")
        cmd = (
            "$ErrorActionPreference='SilentlyContinue'; "
            "Wait-Process -Id " + str(os.getpid()) + " -Timeout 60; "
            "$ok=$false; for($i=0;$i -lt 40 -and -not $ok;$i++){ try { "
            "if(Test-Path -LiteralPath '" + old + "'){Remove-Item -LiteralPath '" + old + "' -Force}; "
            "Move-Item -LiteralPath '" + exe + "' -Destination '" + old + "' -Force -ErrorAction Stop; "
            "Move-Item -LiteralPath '" + new + "' -Destination '" + exe + "' -Force -ErrorAction Stop; $ok=$true "
            "} catch { if((-not (Test-Path -LiteralPath '" + exe + "')) -and (Test-Path -LiteralPath '" + old + "')){"
            "Move-Item -LiteralPath '" + old + "' -Destination '" + exe + "' -Force}; Start-Sleep -Milliseconds 500 } }; "
            "$env:CLIP_ENGINE_NO_BROWSER='1'; Start-Process -FilePath '" + exe + "'"
        )
        subprocess.Popen(["powershell.exe", "-NoProfile", "-NonInteractive",
                          "-ExecutionPolicy", "Bypass", "-Command", cmd],
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                         | getattr(subprocess, "DETACHED_PROCESS", 0),
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        threading.Timer(2.0, lambda: os._exit(0)).start()


def clean_leftovers(executable=None):
    """Deletes the old exe a stand-alone update left behind."""
    try:
        exe = Path(executable or sys.executable).resolve()
        for name in ("ClipEngine.old.exe", "ClipEngine.update.exe"):
            f = exe.with_name(name)
            if f.exists() and f != exe:
                f.unlink()
    except OSError:
        pass
