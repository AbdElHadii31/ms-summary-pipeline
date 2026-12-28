"""Prepare the transparent retina MS SUMMARIES emblem PNG from the raw JPEG logo.

Usage:
    python -m renderer.scripts.prepare_logo
    python renderer/scripts/prepare_logo.py [input.jpeg] [output.png] [--height 160]
"""

from __future__ import annotations

import argparse
from collections import deque
from pathlib import Path

from PIL import Image

ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"
DEFAULT_INPUT = ASSETS_DIR / "ms_summaries_logo_raw.jpeg"
DEFAULT_OUTPUT = ASSETS_DIR / "ms_summaries_mark.png"
DEFAULT_HEIGHT = 160


def _image_pixels(img: Image.Image) -> list:
    if hasattr(img, "get_flattened_data"):
        return list(img.get_flattened_data())
    return list(img.getdata())


def _find_emblem_band(img_rgb: Image.Image, ink_threshold: int = 235) -> tuple[int, int]:
    """Detect the top horizontal ink band (M+S stethoscope emblem), excluding the lower wordmark."""
    w, h = img_rgb.size
    data = _image_pixels(img_rgb)

    bands: list[tuple[int, int]] = []
    in_band = False
    start = 0
    for y in range(h):
        row_offset = y * w
        has_ink = False
        for x in range(w):
            r, g, b = data[row_offset + x]
            if r < ink_threshold or g < ink_threshold or b < ink_threshold:
                has_ink = True
                break
        if has_ink and not in_band:
            start = y
            in_band = True
        elif not has_ink and in_band:
            bands.append((start, y - 1))
            in_band = False
    if in_band:
        bands.append((start, h - 1))

    if not bands:
        raise ValueError("No non-white emblem pixels found in source image.")

    # Pick the tallest/first primary band (the M+S emblem sits above the SUMMARIES wordmark)
    y0, y1 = bands[0]
    pad = 8
    return max(0, y0 - pad), min(h, y1 + pad + 1)


def _crop_horizontal_bounds(img_rgb: Image.Image, ink_threshold: int = 235) -> Image.Image:
    w, h = img_rgb.size
    px = img_rgb.load()
    min_x, max_x = w, 0
    for y in range(h):
        for x in range(w):
            r, g, b = px[x, y]
            if r < ink_threshold or g < ink_threshold or b < ink_threshold:
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
    pad = 8
    return img_rgb.crop((max(0, min_x - pad), 0, min(w, max_x + pad + 1), h))


def _white_to_alpha(
    img_rgb: Image.Image,
    *,
    bg_threshold: int = 240,
    edge_soft_low: int = 205,
    min_interior_hole_px: int = 400,
) -> Image.Image:
    """Convert near-white exterior + large interior background loops to alpha with smooth anti-aliasing.

    Preserves small internal metallic specular highlights (such as the stethoscope diaphragm center)
    while mathematically un-premultiplying semi-transparent boundary pixels against white to avoid
    milky fringes on tinted or dark surfaces.
    """
    w, h = img_rgb.size
    rgb = _image_pixels(img_rgb)
    n = w * h

    # 1. Identify candidate near-white background pixels (R,G,B > bg_threshold)
    is_near_white = bytearray(n)
    for i, (r, g, b) in enumerate(rgb):
        if r > bg_threshold and g > bg_threshold and b > bg_threshold:
            is_near_white[i] = 1

    # 2. Connected-component labeling on near-white pixels:
    #    Keep as transparent any component touching the image border OR large enough to be
    #    an open loop inside the S ribbon / stethoscope (excluding tiny metallic highlights).
    visited = bytearray(n)
    is_bg = bytearray(n)

    for start in range(n):
        if not is_near_white[start] or visited[start]:
            continue
        comp: list[int] = []
        touches_border = False
        q: deque[int] = deque([start])
        visited[start] = 1

        while q:
            idx = q.popleft()
            comp.append(idx)
            x = idx % w
            y = idx // w
            if x == 0 or y == 0 or x == w - 1 or y == h - 1:
                touches_border = True
            if x > 0:
                ni = idx - 1
                if is_near_white[ni] and not visited[ni]:
                    visited[ni] = 1
                    q.append(ni)
            if x + 1 < w:
                ni = idx + 1
                if is_near_white[ni] and not visited[ni]:
                    visited[ni] = 1
                    q.append(ni)
            if y > 0:
                ni = idx - w
                if is_near_white[ni] and not visited[ni]:
                    visited[ni] = 1
                    q.append(ni)
            if y + 1 < h:
                ni = idx + w
                if is_near_white[ni] and not visited[ni]:
                    visited[ni] = 1
                    q.append(ni)

        if touches_border or len(comp) >= min_interior_hole_px:
            for idx in comp:
                is_bg[idx] = 1

    # 3. Build a 2-pixel transition collar around transparent background for smooth anti-aliasing
    collar = bytearray(n)
    frontier = [i for i in range(n) if is_bg[i]]
    for _step in range(2):
        next_frontier: list[int] = []
        for idx in frontier:
            x = idx % w
            y = idx // w
            for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
                if 0 <= nx < w and 0 <= ny < h:
                    ni = ny * w + nx
                    if not is_bg[ni] and not collar[ni]:
                        collar[ni] = 1
                        next_frontier.append(ni)
        frontier = next_frontier

    # 4. Assemble RGBA pixels with un-premultiplied white de-fringing on collar pixels
    out_pixels: list[tuple[int, int, int, int]] = [(0, 0, 0, 0)] * n
    span = max(1, bg_threshold - edge_soft_low)

    for i, (r, g, b) in enumerate(rgb):
        if is_bg[i]:
            out_pixels[i] = (0, 0, 0, 0)
            continue
        if collar[i]:
            min_c = min(r, g, b)
            if min_c >= bg_threshold:
                out_pixels[i] = (0, 0, 0, 0)
                continue
            if min_c > edge_soft_low:
                alpha_f = (bg_threshold - min_c) / span
                alpha_i = max(1, min(255, round(alpha_f * 255)))
                # Un-premultiply color from white background: C = (P - 255*(1-a)) / a
                inv = 1.0 / alpha_f
                cr = max(0, min(255, round((r - 255.0 * (1.0 - alpha_f)) * inv)))
                cg = max(0, min(255, round((g - 255.0 * (1.0 - alpha_f)) * inv)))
                cb = max(0, min(255, round((b - 255.0 * (1.0 - alpha_f)) * inv)))
                out_pixels[i] = (cr, cg, cb, alpha_i)
                continue
        out_pixels[i] = (r, g, b, 255)

    out = Image.new("RGBA", (w, h))
    out.putdata(out_pixels)
    return out


def prepare_logo(
    input_path: str | Path = DEFAULT_INPUT,
    output_path: str | Path = DEFAULT_OUTPUT,
    *,
    target_height: int = DEFAULT_HEIGHT,
) -> tuple[Path, tuple[int, int]]:
    """Crop the M+S emblem, key white background to alpha, resize to retina height, and save PNG."""
    src = Path(input_path)
    dst = Path(output_path)
    if not src.is_file():
        raise FileNotFoundError(f"Raw logo file not found: {src}")

    img_rgb = Image.open(src).convert("RGB")
    y0, y1 = _find_emblem_band(img_rgb)
    band = img_rgb.crop((0, y0, img_rgb.width, y1))
    cropped = _crop_horizontal_bounds(band)

    rgba = _white_to_alpha(cropped)
    bbox = rgba.getbbox()
    if bbox is None:
        raise ValueError("Processed emblem image is completely transparent.")
    trimmed = rgba.crop(bbox)

    scale = target_height / trimmed.height
    target_width = max(1, round(trimmed.width * scale))
    resized = trimmed.resize((target_width, target_height), Image.Resampling.LANCZOS)

    dst.parent.mkdir(parents=True, exist_ok=True)
    resized.save(dst, format="PNG", optimize=True)
    return dst, resized.size


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prepare transparent MS SUMMARIES emblem PNG.")
    parser.add_argument("input_path", nargs="?", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("output_path", nargs="?", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--height", type=int, default=DEFAULT_HEIGHT, help="Target PNG height in px (default: 160).")
    args = parser.parse_args(argv)

    out_path, size = prepare_logo(args.input_path, args.output_path, target_height=args.height)
    print(f"Prepared emblem: {out_path} ({size[0]}x{size[1]} RGBA, {out_path.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
