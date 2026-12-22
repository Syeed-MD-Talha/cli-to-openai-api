"""Draws icon.ico (run by build.bat): two points joined by a line. Put your own icon.ico here to replace it."""
from pathlib import Path

from PIL import Image, ImageDraw

target = Path(__file__).with_name("icon.ico")
if not target.exists():
    big = Image.new("RGBA", (1024, 1024))
    d = ImageDraw.Draw(big)
    d.rounded_rectangle((32, 32, 992, 992), 232, fill="#2336D9")
    d.line((300, 512, 640, 512), fill="white", width=84)
    d.ellipse((180, 392, 420, 632), fill="white")
    d.ellipse((584, 372, 864, 652), fill="white")
    d.ellipse((664, 452, 784, 572), fill="#2336D9")
    big.resize((256, 256), Image.LANCZOS).save(target, sizes=[(s, s) for s in (16, 20, 24, 32, 40, 48, 64, 128, 256)])
