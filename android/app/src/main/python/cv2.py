"""Stand-in for the few OpenCV calls Clip Engine makes, using Android's face detector (the real OpenCV adds ~60 MB)."""
from PIL import Image

COLOR_BGR2GRAY = 0


class data:  # noqa: N801
    haarcascades = "."


def imread(path):
    return Image.open(path).convert("RGBA")


def cvtColor(img, _code):  # noqa: N802
    return img


class CascadeClassifier:
    def __init__(self, _path):
        pass

    def detectMultiScale(self, img, *_a, **_k):  # noqa: N802
        import phone
        f = phone.face_in(img.tobytes(), *img.size)
        return [f] if f else []
