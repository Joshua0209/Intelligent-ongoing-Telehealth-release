#!/usr/bin/env python3
"""Build the pictures of the root README.

    python3 docs/report/package.py     first: puts the labelled figures into docs/report/dist/*.zip
    python3 docs/images/build.py       needs Pillow and pdftoppm (Poppler)

hero.jpg places the device photo, the comparison capture and the forecast capture next to each other. The other
pictures are figures of the written report at screen resolution. Only cropping, scaling and framing; the labels were
drawn by docs/report/figures/fig-*.tex.
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

HERE = Path(__file__).resolve().parent
REPORT = HERE.parent / "report"
BORDER_PT = 3  # package.py exports the stand-alone figures with this white border
FIGURES = {  # figure in the ZIP -> (file here, dpi that keeps the picture inside at its own resolution, cut the border)
    "fig-photo": ("hardware.jpg", 490, True),
    "fig-compare": ("compare.png", 380, True),
    "fig-pages": ("pages.png", 400, False),
    "chart-timeline": ("timeline.png", 400, False),
}

WIDTH, PAD, GAP, BAR, RADIUS = 2400, 70, 40, 44, 18
NAVY, TEAL, CHROME = (24, 48, 84), (18, 78, 72), (32, 35, 41)
BUTTONS = ((255, 95, 87), (254, 188, 46), (40, 200, 64))


def figures() -> None:
    archives = sorted((REPORT / "dist").glob("*.zip"))
    if not archives:
        sys.exit("run docs/report/package.py first: the labelled figures come from its ZIP")
    with zipfile.ZipFile(archives[0]) as archive, tempfile.TemporaryDirectory() as folder:
        for figure, (name, dpi, cut) in FIGURES.items():
            pdf = Path(archive.extract(f"figures/{figure}.pdf", folder))
            subprocess.run(["pdftoppm", "-r", str(dpi), "-png", "-singlefile", pdf, pdf.with_suffix("")], check=True)
            image = Image.open(pdf.with_suffix(".png")).convert("RGB")
            if cut:
                edge = round(BORDER_PT / 72 * dpi)
                image = image.crop((edge, edge, image.width - edge, image.height - edge))
            save(image, name)


def fit(image: Image.Image, width: int) -> Image.Image:
    return image.resize((width, round(image.height * width / image.width)), Image.Resampling.LANCZOS)


def rounded(image: Image.Image) -> Image.Image:
    mask = Image.new("L", (image.width * 4, image.height * 4))
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, mask.width - 1, mask.height - 1), RADIUS * 4, fill=255)
    card = image.convert("RGBA")
    card.putalpha(mask.resize(image.size, Image.Resampling.LANCZOS))
    return card


def window(image: Image.Image, width: int) -> Image.Image:
    """The capture below a plain title bar."""
    page = fit(image, width)
    frame = Image.new("RGB", (width, page.height + BAR), CHROME)
    draw = ImageDraw.Draw(frame)
    for i, colour in enumerate(BUTTONS):
        draw.ellipse((22 + 30 * i, BAR // 2 - 8, 38 + 30 * i, BAR // 2 + 8), fill=colour)
    frame.paste(page, (0, BAR))
    return rounded(frame)


def place(canvas: Image.Image, card: Image.Image, x: int, y: int) -> None:
    shadow = Image.new("RGBA", canvas.size)
    shadow.paste((0, 0, 0, 255), (x, y + 14), card.getchannel("A").point(lambda alpha: alpha // 2))
    canvas.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(26)))
    canvas.alpha_composite(card, (x, y))


def hero() -> None:
    photo = Image.open(REPORT / "figures/photo-devices.jpg").convert("RGB")
    compare = Image.open(REPORT / "figures/captures/compare-2026-12-22.png").convert("RGB")
    forecast = Image.open(REPORT / "figures/captures/forecast-2026-12-24.png").convert("RGB")
    ratios = [image.height / image.width for image in (photo, compare, forecast)]
    room = WIDTH - 2 * PAD - GAP
    left = round((ratios[2] * room - GAP) / sum(ratios))  # both columns end at the same height
    top, bottom, side = rounded(fit(photo, left)), window(compare, left), window(forecast, room - left)
    size = (WIDTH, 2 * PAD + side.height)
    blend = Image.linear_gradient("L").rotate(90).resize(size)
    canvas = Image.composite(Image.new("RGB", size, TEAL), Image.new("RGB", size, NAVY), blend).convert("RGBA")
    place(canvas, top, PAD, PAD)
    place(canvas, bottom, PAD, PAD + top.height + GAP)
    place(canvas, side, PAD + left + GAP, PAD)
    save(canvas.convert("RGB"), "hero.jpg")


def save(image: Image.Image, name: str) -> None:
    image.save(HERE / name, optimize=True, **({"quality": 88, "subsampling": 0} if name.endswith(".jpg") else {}))
    print(f"wrote {name} {image.size} {(HERE / name).stat().st_size // 1000} kB")


if __name__ == "__main__":
    figures()
    hero()
