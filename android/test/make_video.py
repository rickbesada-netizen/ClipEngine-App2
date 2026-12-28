"""A 75-second 1280x720 video: a person's face on camera, with known spoken words."""
import shutil
import subprocess
import sys
import urllib.request
import wave

FACE = "https://github.com/intel-iot-devkit/sample-videos/raw/master/head-pose-face-detection-female.mp4"
SPEECH = ("The biggest mistake I ever made was selling too early. I watched the price run for three more weeks without me. "
          "Here is the truth about trading that nobody wants to tell you. You do not need more strategies, you need more patience. "
          "I lost ten thousand dollars in one single day because I refused to accept that I was wrong. "
          "That night I wrote down one rule and I have never broken it since. Never risk money that you cannot afford to lose. "
          "People always ask me what changed after that. The answer is simple. I stopped trying to win every trade. "
          "I started protecting my account first, and the profit followed on its own. "
          "If you remember one thing from this video, remember this. Survive first, and then get rich slowly.")
with urllib.request.urlopen(FACE, timeout=60) as r, open("face.mp4", "wb") as f:
    shutil.copyfileobj(r, f)
print("face video downloaded", flush=True)
subprocess.run(["espeak-ng", "-v", "en-us", "-s", "150", "-w", "speech.wav", SPEECH], check=True, timeout=60)
with wave.open("speech.wav") as w:
    seconds = w.getnframes() / w.getframerate()
print(f"speech is {seconds:.0f}s", flush=True)
subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-stream_loop", "-1", "-i", "face.mp4", "-i", "speech.wav", "-map", "0:v", "-map", "1:a", "-t", f"{seconds:.2f}", "-vf",
                "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720", "-r", "30", "-c:v", "libx264", "-preset", "fast",
                "-c:a", "aac", "-ar", "48000", sys.argv[1]], check=True, timeout=300)
