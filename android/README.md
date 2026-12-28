# Clip Engine for Android

Clip Engine running entirely on the phone: it downloads, transcribes, picks moments, tracks faces and renders on the device. No PC needed.

## Install
1. On GitHub open **Actions**, then the newest green **Build Clip Engine for Android** run on the `android-app` branch (sign in to GitHub first).
2. Under **Artifacts** download **ClipEngine-android**. It's a zip: open it in Files and tap the APK inside.
3. Android asks to allow installs from that app: allow it, then press Install. Play Protect may warn because the app isn't from the Play Store.

Needs Android 8 or newer and a 64-bit phone. A newer APK installs over the old one and keeps your clips.

## Good to know
- The first video downloads a speech model once (about 60 MB for Balanced).
- Jobs carry on with the screen off or other apps open, and resume if Android closes the app. Some phones stop background apps harder: set the app's battery use to Unrestricted.
- In YouTube or Kick press **Share > Clip Engine** to send a link in.
- Clips live inside the app: uninstalling deletes them. **Save to gallery** puts a copy in Movies/Clip Engine.
- The video downloader (yt-dlp) updates itself daily; the app itself doesn't. Install a new APK for new features.

## How it's put together
- `app/` (shared with Windows) is used as it is; `phone.py` swaps the PC-only parts: whisper.cpp for faster-whisper, ML Kit for OpenCV and RapidOCR.
- The engine runs in its own process, so the window closing never stops a render. Its local address needs a key only the app's window has.
- `tools/ffmpeg_libs.py` gathers ffmpeg and fails the build if a library is missing. `test/emulator_test.py` makes real clips on an Android 14 emulator on every push.
- `sideload.keystore` is public, so anyone could sign an APK that installs over this one. Only install APKs from your own builds; use a private key before sharing the app or putting it on the Play Store.
- ffmpeg here is a GPL build (from youtubedl-android / Termux), which matters if you distribute the app.
