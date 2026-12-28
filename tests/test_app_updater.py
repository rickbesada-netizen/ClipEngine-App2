"""Offline release-check tests. These do not download or install anything."""
import sys
import unittest
import unittest.mock
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import app_updater


def release(build, *, digest="sha256:" + "a" * 64):
    tag = f"v1.1.{build}"
    return {
        "tag_name": tag,
        "assets": [{
            "name": "ClipEngineSetup.exe",
            "browser_download_url": (
                "https://github.com/rickbesada-netizen/ClipEngine-App2/releases/download/"
                + tag + "/ClipEngineSetup.exe"),
            "size": 150_000_000, "digest": digest, "state": "uploaded",
        }]
    }


class UpdateTests(unittest.TestCase):
    def test_newer_release(self):
        self.assertEqual(app_updater.parse_release(release(51), 50)["build"], 51)

    def test_current_and_old_releases_are_not_updates(self):
        self.assertIsNone(app_updater.parse_release(release(50), 50))
        self.assertIsNone(app_updater.parse_release(release(49), 50))

    def test_rejects_bad_digest_and_url(self):
        self.assertIsNone(app_updater.parse_release(release(51, digest=""), 50))
        bad = release(51)
        bad["assets"][0]["browser_download_url"] = "https://example.org/ClipEngineSetup.exe"
        self.assertIsNone(app_updater.parse_release(bad, 50))

    def test_rejects_unrelated_software_release(self):
        bad = release(51)
        bad["tag_name"] = "v9.9.999"
        self.assertIsNone(app_updater.parse_release(bad, 50))

    def test_installed_mode_distinguishes_portable(self):
        root = Path("C:/Users/Example/AppData/Local")
        self.assertTrue(app_updater.installed_executable(
            root / "Programs/ClipEngine/ClipEngine.exe", root))
        self.assertFalse(app_updater.installed_executable(
            Path("C:/Users/Example/Downloads/ClipEngine.exe"), root))


if __name__ == "__main__":
    unittest.main()


class PortableUpdateTests(unittest.TestCase):
    def test_release_carries_the_portable_exe(self):
        r = release(51)
        r["assets"].append({"name": "ClipEngine.exe", "size": 150_000_000, "digest": "sha256:" + "b" * 64, "state": "uploaded",
                            "browser_download_url": "https://github.com/rickbesada-netizen/ClipEngine-App2/releases/download/v1.1.51/ClipEngine.exe"})
        got = app_updater.parse_release(r, 50)
        self.assertEqual((got["sha256"], got["portable"]["sha256"]), ("a" * 64, "b" * 64))

    def test_release_without_portable_still_updates_installs(self):
        got = app_updater.parse_release(release(51), 50)
        self.assertNotIn("portable", got)

    def test_portable_copy_can_update(self):
        svc = app_updater.UpdateService(50, executable="C:/Users/Example/Downloads/ClipEngine.exe", localappdata="C:/Users/Example/AppData/Local")
        import sys as _s
        old = getattr(_s, "frozen", None)
        _s.frozen = True
        try:
            with unittest.mock.patch.object(app_updater, "_is_windows", return_value=True):
                self.assertTrue(svc.is_portable() and svc.can_update())
        finally:
            if old is None:
                del _s.frozen
        dev = app_updater.UpdateService("dev", executable="C:/x/ClipEngine.exe")
        self.assertFalse(dev.can_update())

    def test_portable_start_uses_the_exe_asset(self):
        svc = app_updater.UpdateService(50, executable="C:/Users/Example/Downloads/ClipEngine.exe", localappdata="C:/L")
        svc._release = {"build": 51, "url": "setup", "sha256": "a", "size": 2, "portable": {"url": "exe", "sha256": "b", "size": 3}}
        seen = {}
        with unittest.mock.patch.object(svc, "can_update", return_value=True), \
             unittest.mock.patch.object(svc, "_download_install", lambda c: seen.update(c)):
            self.assertTrue(svc.start()["ok"]); svc._worker.join()
        self.assertEqual((seen["url"], seen["mode"]), ("exe", "portable"))
