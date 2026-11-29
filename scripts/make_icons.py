"""Draws the app icons (week 11 PWA): a «U» monogram in the brand colours of variant 11
(docs/design_tokens.md: signal yellow #F5C400 on ink #111111).

Run `uv run python scripts/make_icons.py`; the PNGs land in app/static/icons/ and are
committed (small, and the Docker image copies app/ as it is). Drawn from shapes, not a font, so
the output is the same on every machine.
"""

from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent.parent / "app" / "static" / "icons"
INK = (0x11, 0x11, 0x11, 255)
SIGNAL = (0xF5, 0xC4, 0x00, 255)
SCALE = 4  # draw large, then shrink: smooth edges


def _u_mask(size: int, letter: float) -> Image.Image:
    """An L-mode mask of a «U» `letter` x size wide and tall, centred."""
    big = size * SCALE
    mask = Image.new("L", (big, big), 0)
    draw = ImageDraw.Draw(mask)
    s = letter * big
    w = s * 0.24  # stroke
    left = (big - s) / 2
    top = (big - s) / 2
    right = left + s
    bottom = top + s
    r = s / 2  # the bowl is a half-ring as wide as the letter
    mid = bottom - r
    draw.rectangle([left, top, left + w, mid], fill=255)
    draw.rectangle([right - w, top, right, mid], fill=255)
    draw.pieslice([left, mid - r, right, bottom], 0, 180, fill=255)
    draw.pieslice([left + w, mid - r + w, right - w, bottom - w], 0, 180, fill=0)
    return mask.resize((size, size), Image.Resampling.LANCZOS)


def icon(size: int, *, letter: float, radius: float) -> Image.Image:
    """`radius` is the corner radius as a share of the size; 0 fills the whole square."""
    big = size * SCALE
    plate = Image.new("L", (big, big), 0)
    ImageDraw.Draw(plate).rounded_rectangle(
        [0, 0, big - 1, big - 1], radius=int(radius * big), fill=255
    )
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    image.paste(Image.new("RGBA", (size, size), INK), mask=plate.resize((size, size)))
    image.paste(Image.new("RGBA", (size, size), SIGNAL), mask=_u_mask(size, letter))
    return image


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    icon(192, letter=0.56, radius=0.22).save(OUT / "icon-192.png", optimize=True)
    icon(512, letter=0.56, radius=0.22).save(OUT / "icon-512.png", optimize=True)
    # Maskable: full-bleed, the mark well inside the central 80 % safe zone.
    icon(512, letter=0.46, radius=0).save(OUT / "icon-maskable-512.png", optimize=True)
    # iOS draws its own corners and wants no transparency.
    icon(180, letter=0.56, radius=0).convert("RGB").save(
        OUT / "apple-touch-icon.png", optimize=True
    )
    print(f"icons written to {OUT}")


if __name__ == "__main__":
    main()
