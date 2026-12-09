"""Regenerate the desktop app's icon sources from web/logo.png (needs Pillow).

    python3 apps/desktop/scripts/make_icons.py
    cd apps/desktop && npx tauri icon src-tauri/icons/app-icon.png

The logo is only 66 px and a single colour, so it is upscaled through its
alpha channel and re-thresholded, which keeps the edges sharp at 1024 px.
Outputs (in src-tauri/icons):
  app-icon.png       1024 px source for ``tauri icon`` (.icns, .ico, PNGs)
  tray-template.png  macOS menu-bar icon: black + alpha, recoloured by macOS
  tray.png           coloured tray icon for Windows and Linux
A higher-resolution logo can replace web/logo.png at any time; rerun both commands.
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parents[3]
LOGO = ROOT / "web" / "logo.png"
ICONS = Path(__file__).resolve().parents[1] / "src-tauri" / "icons"
BLUE = (0, 85, 184)


def smooth_mask(size: int) -> Image.Image:
    """The logo's alpha channel at ``size`` px with crisp, anti-aliased edges."""
    alpha = Image.open(LOGO).convert("RGBA").getchannel("A")
    big = alpha.resize((size, size), Image.LANCZOS).filter(ImageFilter.GaussianBlur(size / 260))
    # Smoothstep around 50 % opacity: sharp edge, one or two pixels of anti-aliasing.
    lo, hi = 112, 144
    return big.point(lambda v: 0 if v <= lo else 255 if v >= hi else round((v - lo) / (hi - lo) * 255))


def glyph(size: int, colour: tuple[int, int, int]) -> Image.Image:
    mask = smooth_mask(size)
    out = Image.new("RGBA", (size, size), colour + (0,))
    out.putalpha(mask)
    return out


def app_icon() -> Image.Image:
    """macOS-style rounded square: white tile, the blue mark at about 62 % of the tile."""
    canvas = 1024
    tile = 824  # Apple's icon grid: 824 px tile on a 1024 px canvas
    radius = 185
    offset = (canvas - tile) // 2
    shadow = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        (offset, offset + 10, offset + tile, offset + tile + 10), radius, fill=(0, 0, 0, 90)
    )
    icon = shadow.filter(ImageFilter.GaussianBlur(14))
    tile_img = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
    ImageDraw.Draw(tile_img).rounded_rectangle((offset, offset, offset + tile, offset + tile), radius, fill=(255, 255, 255, 255))
    icon = Image.alpha_composite(icon, tile_img)
    mark_size = 512
    mark = glyph(mark_size, BLUE)
    layer = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
    layer.paste(mark, ((canvas - mark_size) // 2, (canvas - mark_size) // 2), mark)
    return Image.alpha_composite(icon, layer)


def tray_icon(canvas: int, size: int, colour: tuple[int, int, int]) -> Image.Image:
    mark = glyph(size * 8, colour).resize((size, size), Image.LANCZOS)
    out = Image.new("RGBA", (canvas, canvas), colour + (0,))
    out.paste(mark, ((canvas - size) // 2, (canvas - size) // 2), mark)
    return out


def main() -> None:
    ICONS.mkdir(parents=True, exist_ok=True)
    app_icon().save(ICONS / "app-icon.png")
    # 22 pt menu bar at 2x: 44 px canvas, 36 px glyph.
    template = tray_icon(44, 36, (0, 0, 0))
    template.save(ICONS / "tray-template.png")
    tray_icon(64, 60, BLUE).save(ICONS / "tray.png")
    # Sanity check: the template is pure black with alpha, as macOS expects.
    r, g, b, _ = template.split()
    assert not ImageChops.add(ImageChops.add(r, g), b).getbbox()
    for name in ("app-icon.png", "tray-template.png", "tray.png"):
        print(ICONS / name, Image.open(ICONS / name).size)


if __name__ == "__main__":
    main()
