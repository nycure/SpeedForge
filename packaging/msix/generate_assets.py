from __future__ import annotations

from pathlib import Path
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
ICO_PATH = ROOT / "packaging" / "speedforge.ico"
ASSETS_DIR = ROOT / "packaging" / "msix" / "Assets"
STORE_ASSETS_DIR = ROOT / "dist" / "store-assets"

DARK_BG = (15, 14, 13, 255)  # #0F0E0D Warm Editorial primary ink


def load_base_icon() -> Image.Image:
    im = Image.open(ICO_PATH)
    # Pillow exposes available ICO frame dimensions via im.info["sizes"]; pick the largest explicitly
    sizes = sorted(getattr(im, "info", {}).get("sizes", []), reverse=True)
    if sizes and max(im.size) < max(sizes[0]):
        try:
            im.size = sizes[0]
        except Exception:
            pass
    im.load()
    return im.convert("RGBA")


def make_centered_canvas(
    src: Image.Image,
    width: int,
    height: int,
    icon_frac: float,
    bg: tuple[int, int, int, int] | None,
) -> Image.Image:
    canvas = Image.new("RGBA", (width, height), bg if bg is not None else (0, 0, 0, 0))
    target_side = max(1, int(round(min(width, height) * icon_frac)))
    resized = src.resize((target_side, target_side), Image.Resampling.LANCZOS)
    x = (width - target_side) // 2
    y = (height - target_side) // 2
    canvas.alpha_composite(resized, (x, y))
    return canvas


def main() -> None:
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    STORE_ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    base = load_base_icon()

    specs = [
        (ASSETS_DIR / "StoreLogo.png", 50, 50, 0.88, None),
        (ASSETS_DIR / "Square44x44Logo.png", 44, 44, 0.88, None),
        (ASSETS_DIR / "Square44x44Logo.targetsize-24_altform-unplated.png", 24, 24, 1.0, None),
        (ASSETS_DIR / "Square44x44Logo.targetsize-48_altform-unplated.png", 48, 48, 1.0, None),
        (ASSETS_DIR / "Square44x44Logo.targetsize-256_altform-unplated.png", 256, 256, 1.0, None),
        (ASSETS_DIR / "Square150x150Logo.png", 150, 150, 0.66, DARK_BG),
        (ASSETS_DIR / "Square310x310Logo.png", 310, 310, 0.62, DARK_BG),
        (ASSETS_DIR / "Wide310x150Logo.png", 310, 150, 0.72, DARK_BG),
        (STORE_ASSETS_DIR / "StoreListingLogo-300x300.png", 300, 300, 0.86, DARK_BG),
    ]

    for out_path, w, h, frac, bg in specs:
        img = make_centered_canvas(base, w, h, frac, bg)
        img.save(out_path, format="PNG")
        print(f"Generated {out_path.relative_to(ROOT)} ({w}x{h})")


if __name__ == "__main__":
    main()
