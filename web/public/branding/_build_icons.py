"""Generate the icon set from the master K logo.

Usage:
    python web/public/branding/_build_icons.py <master-logo-image>

The master logo is NOT in the repo (it is a design source file), so the path
is passed in instead of being hardcoded to the author's machine.

Two families come out of this script, and they are deliberately different:

  favicon-* / favicon.ico   the *app* icon — the disc on transparent ground,
                            in every size Windows asks for. This file is also
                            what PyInstaller burns into the EXE
                            (scripts/build_binary.py), so it is the single
                            source of the app's icon identity.
  kairos-icon-*.png         the in-page brand mark — the square render, used
                            next to the wordmark in the topbar.

The favicon family used to keep the white card the master render sits on, and
was written as a *single* 64px ICO frame. On a 32px taskbar slot Windows then
downscaled a card-with-a-small-disc and the result looked soft and washed out
("图标很模糊"). Cropping to the disc and shipping 16→256px frames fixes that.
"""
import sys
from pathlib import Path
from PIL import Image, ImageDraw, ImageOps

if len(sys.argv) < 2:
    raise SystemExit(__doc__.strip().splitlines()[-1].strip())
SRC = Path(sys.argv[1]).expanduser()
if not SRC.is_file():
    raise SystemExit(f"master logo not found: {SRC}")
OUT_DIR = Path(__file__).resolve().parent
OUT_DIR.mkdir(parents=True, exist_ok=True)

#: Every frame Windows can ask an EXE icon for: 16/24/32 in the taskbar and
#: title bar, 48/64 in Explorer, 128/256 in Alt-Tab and the large-icon views.
ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)

#: Geometry of the disc inside the 512px export (measured, not guessed). The
#: radius stops inside the disc's outer rim on purpose — a slightly larger value
#: leaves a ring of the white card behind and the mark gets a pale halo at 16px.
DISC_CENTER = (255.5, 256.0)
DISC_RADIUS = 226.0
#: The disc fills 94% of the canvas: Windows icons need a little air, or the
#: mark looks oversized next to every other taskbar icon.
DISC_FILL = 0.94

# The source is a square render. PIL opens the JPEG and we just resize — the
# disc is already round so no additional masking is needed for the square set.
img = Image.open(SRC).convert("RGBA")

# Square-crop (in case the source isn't quite square)
w, h = img.size
side = min(w, h)
img = ImageOps.fit(img, (side, side), method=Image.LANCZOS, centering=(0.5, 0.5))


def _disc_mark(source: Image.Image, canvas_px: int = 512) -> Image.Image:
    """Crop *source* down to its black disc, on a transparent square canvas."""
    scale = canvas_px / 512.0
    cx, cy, r = DISC_CENTER[0] * scale, DISC_CENTER[1] * scale, DISC_RADIUS * scale
    target = max(1, int(canvas_px * DISC_FILL))

    crop = source.crop((int(cx - r), int(cy - r), int(cx + r), int(cy + r)))
    crop = crop.resize((target, target), Image.LANCZOS)

    # Draw the mask at 4x and downsample: a 1x ellipse gives a visibly jagged
    # rim once the icon is scaled up in Alt-Tab.
    mask = Image.new("L", (target * 4, target * 4), 0)
    ImageDraw.Draw(mask).ellipse((2, 2, target * 4 - 2, target * 4 - 2), fill=255)
    mask = mask.resize((target, target), Image.LANCZOS)

    canvas = Image.new("RGBA", (canvas_px, canvas_px), (0, 0, 0, 0))
    off = (canvas_px - target) // 2
    canvas.paste(crop, (off, off), mask)
    return canvas


mark = _disc_mark(img)

# --- app icon: favicon.ico carries every frame, favicon-*.png the web sizes ---
mark.save(OUT_DIR / "favicon.ico", format="ICO",
          sizes=[(s, s) for s in ICO_SIZES])
print(f"wrote favicon.ico: {len(ICO_SIZES)} frames "
      f"{'/'.join(str(s) for s in ICO_SIZES)}")

for size in (16, 32, 48, 96, 256):
    name = f"favicon-{size}.png"
    mark.resize((size, size), Image.LANCZOS).save(OUT_DIR / name, "PNG", optimize=True)
    print(f"wrote {name}: {size}x{size}")

# index.html's canonical PNG (kept at 256: it is what Chromium hands the
# window manager for the taskbar / Alt-Tab thumbnail).
mark.resize((256, 256), Image.LANCZOS).save(OUT_DIR / "favicon.png", "PNG", optimize=True)
print("wrote favicon.png: 256x256")

# --- in-page brand mark: the square render, unchanged -----------------------
for size, name in [
    (64, "kairos-icon-64.png"),
    (128, "kairos-icon-128.png"),
    (256, "kairos-icon-256.png"),
    (512, "kairos-icon-512.png"),
]:
    img.resize((size, size), Image.LANCZOS).save(OUT_DIR / name, "PNG", optimize=True)
    print(f"wrote {name}: {size}x{size}")
