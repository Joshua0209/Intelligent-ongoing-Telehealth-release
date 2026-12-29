#!/usr/bin/env python3
"""Crop the photo of figure 3 and the screenshot of figure 8 (needs Pillow).

    python3 docs/report/figures/images.py

The photo comes from the presentation assets, the screenshot from captures/; figures 7 and 11 use captures/ as they are.
Only cropping, scaling and removal of the camera metadata; no pixel is retouched. The labels on top are drawn by the
fig-*.tex files.
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image

HERE = Path(__file__).resolve().parent
SLIDES = HERE.parents[1] / "presentation"


def save(image: Image.Image, name: str, quality: int = 88) -> None:
    clean = Image.new("RGB", image.size)  # a new image carries no EXIF
    clean.paste(image.convert("RGB"))
    clean.save(HERE / name, quality=quality, optimize=True)
    print(f"wrote {name} {clean.size}")


def main() -> None:
    photo = Image.open(SLIDES / "assets" / "rpi-demo-slide.jpg")
    k = photo.width / 1568  # the callouts in fig-photo.tex use a copy 1568 units wide, as slides_shared.py does
    save(photo.crop(tuple(round(v * k) for v in (190, 225, 1440, 935))), "photo-devices.jpg", 85)
    forecast = Image.open(HERE / "captures" / "forecast-2026-12-24.png").crop((0, 0, 3144, 1360))
    save(forecast.resize((1700, round(1360 * 1700 / 3144))), "screen-forecast.jpg", 92)


if __name__ == "__main__":
    main()
