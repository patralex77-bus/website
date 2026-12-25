from pathlib import Path
from PIL import Image, ImageOps

root = Path(__file__).resolve().parents[1] / "app/static/images"
def make(source, target, width, quality):
    with Image.open(root / source) as im:
        im = ImageOps.exif_transpose(im)
        im = im.convert("RGBA" if "A" in im.getbands() or "transparency" in im.info else "RGB")
        im.thumbnail((width, 4096), Image.Resampling.LANCZOS)
        im.save(root / target, "WEBP", quality=quality, method=6)
    print(target, (root / target).stat().st_size, flush=True)

for width in (320, 640):
    make("austria-express-logo-v1.png", f"austria-express-logo-v2-{width}.webp", width, 90)
for width in (640, 960, 1344, 1672):
    make("home-hero-wien-wachau-schneeberg-1672.webp", f"home-hero-v2-{width}.webp", width, 76)
