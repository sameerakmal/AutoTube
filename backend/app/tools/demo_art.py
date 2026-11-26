from functools import lru_cache
from math import cos, radians, sin
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from app.core.config import BACKEND_DIR
from app.schemas.video import MediaAsset, MediaCredit

ASSETS = BACKEND_DIR.parent / "fixtures" / "media"
WIDTH, HEIGHT = 1080, 1920
INK = "#edf2fa"
PALE = "#a8b7d2"
BLUE = "#90a9ff"
AMBER = "#ffd4a0"
RULE = "#374b70"


@lru_cache(maxsize=24)
def font(size: int, weight: int = 400):
    face = ImageFont.truetype(str(ASSETS / "Outfit.ttf"), size)
    face.set_variation_by_axes([weight])
    return face


@lru_cache(maxsize=1)
def lunar_texture():
    with Image.open(ASSETS / "lunar-surface.jpg") as source:
        return np.asarray(source.convert("RGB")).copy()


def moon(size: int, phase: float, warmth: float = 0.1) -> Image.Image:
    y, x = np.mgrid[:size, :size]
    x = (x - (size - 1) / 2) / (size / 2 - 1)
    y = ((size - 1) / 2 - y) / (size / 2 - 1)
    radius = np.sqrt(x*x + y*y)
    z = np.sqrt(np.maximum(0.0, 1 - radius**2))
    texture = lunar_texture()
    longitude = np.arctan2(x, z)
    latitude = np.arcsin(np.clip(y, -1, 1))
    tex_x = ((longitude / (2 * np.pi) + 0.5) * texture.shape[1]).astype(int) % texture.shape[1]
    tex_y = ((0.5 - latitude / np.pi) * (texture.shape[0] - 1)).astype(int)
    texture_rgb = texture[tex_y, tex_x].astype(np.float32) / 255
    angle = radians(phase)
    incidence = np.maximum(0, x * sin(angle) + z * cos(angle))
    brightness = (0.075 + 1.32 * incidence**0.64) * (0.73 + 0.27 * z)
    tint = np.asarray([1.04 + warmth, 1.03, 1.15 - warmth])
    surface = np.clip((texture_rgb * 1.15 + 0.045) * brightness[..., None] * tint, 0, 1)
    alpha = np.clip((1.005 - radius) * size * 0.55, 0, 1)
    return Image.fromarray((np.dstack([surface, alpha]) * 255).astype("uint8"), "RGBA")


def background(variant: int) -> Image.Image:
    y, x = np.mgrid[:HEIGHT, :WIDTH].astype(np.float32)
    cool = np.exp(-(((x - 590) / 620)**2 + ((y - 820) / 620)**2))
    warm = np.exp(-(((x - 940) / 480)**2 + ((y - 900) / 330)**2))
    rgb = np.dstack([6 + 13*cool + 14*warm, 12 + 18*cool + 5*warm, 25 + 36*cool])
    rng = np.random.default_rng(24 + variant)
    rgb += rng.normal(0, 0.46, (HEIGHT, WIDTH, 1))
    layer = Image.fromarray(np.clip(rgb, 0, 255).astype("uint8")).convert("RGBA")
    canvas = ImageDraw.Draw(layer)
    for _ in range(155):
        sx, sy = int(rng.integers(0, WIDTH)), int(rng.integers(100, 1390))
        soft = int(rng.integers(26, 91))
        radius = 1 if soft < 83 else 2
        canvas.ellipse((sx-radius, sy-radius, sx+radius, sy+radius), fill=(soft, soft+10, soft+26))
    canvas.line((88, 144, 992, 144), fill=RULE, width=2)
    canvas.line((88, 1340, 992, 1340), fill=RULE, width=2)
    return layer


def place_moon(layer: Image.Image, x: int, y: int, size: int, phase: float, warmth: float = 0.1):
    layer.alpha_composite(moon(size, phase, warmth), (x - size // 2, y - size // 2))


def title(draw: ImageDraw.ImageDraw, chapter: str, lines: tuple[str, str], accent: str):
    draw.text((88, 98), "AUTOTUBE   /   FIELD NOTES", font=font(25, 600), fill=PALE)
    draw.text((992, 98), "ASTRONOMY", font=font(25, 600), fill=accent, anchor="ra")
    draw.text((88, 203), chapter, font=font(35, 600), fill=accent)
    size = 132
    while max(font(size, 650).getlength(line) for line in lines) > 895:
        size -= 2
    for index, line in enumerate(lines):
        draw.text(
            (84, 242 + 126 * index), line, font=font(size, 650),
            fill=INK if index == 0 else accent,
        )


def crosshair(draw, center: tuple[int, int], color=RULE):
    x, y = center
    draw.line((x-12, y, x+12, y), fill=color, width=2)
    draw.line((x, y-12, x, y+12), fill=color, width=2)


def lunar_shot(segment_id: str, path: Path) -> MediaAsset:
    variant = {"hook": 0, "scene_1": 1, "scene_2": 2, "closing": 3}[segment_id]
    poster = background(variant)
    draw = ImageDraw.Draw(poster)
    if segment_id == "hook":
        title(draw, "THE QUESTION", ("WHY THE", "MOON CHANGES"), BLUE)
        draw.ellipse((180, 491, 912, 1223), outline=RULE, width=2)
        draw.ellipse((195, 506, 897, 1208), outline="#202e4d", width=1)
        for center in [(180, 856), (912, 856), (546, 491), (546, 1223)]:
            crosshair(draw, center, BLUE)
        place_moon(poster, 546, 856, 631, 118, 0.28)
        draw.text((540, 1279), "THE SAME MOON, SEEN IN A DIFFERENT LIGHT", font=font(28, 550), fill=PALE, anchor="mm")
    elif segment_id == "scene_1":
        title(draw, "THE EXPERIMENT", ("A BALL.", "A LAMP."), AMBER)
        draw.ellipse((129, 579, 690, 1140), outline=RULE, width=2)
        draw.line((410, 558, 410, 1165), fill="#33466d", width=2)
        for y in (755, 825, 895, 965):
            draw.line((662, y, 896, y), fill="#886b58", width=2)
            draw.polygon(((665, y-7), (651, y), (665, y+7)), fill=AMBER)
        place_moon(poster, 410, 860, 490, 90, 0.24)
        draw.ellipse((849, 744, 1039, 934), outline="#755e60", width=2)
        draw.ellipse((882, 777, 1006, 901), fill="#f5bc89", outline="#ffdfac", width=3)
        draw.text((409, 1203), "MOON", font=font(34, 600), fill=INK, anchor="mm")
        draw.text((943, 974), "SUN", font=font(28, 650), fill=AMBER, anchor="mm")
        draw.text((540, 1279), "SUNLIGHT FALLS ON ONE HEMISPHERE", font=font(27, 550), fill=PALE, anchor="mm")
    elif segment_id == "scene_2":
        title(draw, "THE GEOMETRY", ("THE VIEW", "CHANGES"), BLUE)
        draw.arc((133, 608, 945, 1302), 180, 358, fill=RULE, width=2)
        draw.line((100, 996, 980, 996), fill=RULE, width=2)
        for x, y, phase, label in (
            (228, 997, 125, "CRESCENT"), (540, 864, 90, "QUARTER"), (852, 997, 14, "FULL"),
        ):
            draw.ellipse((x-125, y-125, x+125, y+125), outline=RULE, width=2)
            place_moon(poster, x, y, 225, phase, 0.12)
            draw.text((x, y + 159), label, font=font(29, 600), fill=INK, anchor="mm")
        draw.text((540, 1279), "THE BRIGHT PORTION WE SEE CHANGES", font=font(27, 550), fill=PALE, anchor="mm")
    else:
        title(draw, "THE TAKEAWAY", ("LOOK UP", "TONIGHT."), AMBER)
        for radius in (318, 352, 386):
            draw.arc((540-radius, 859-radius, 540+radius, 859+radius), 16, 326, fill=RULE, width=2)
        for x, y, size, phase in [(324, 921, 180, 121), (540, 843, 272, 83), (762, 797, 175, 37)]:
            place_moon(poster, x, y, size, phase, 0.17)
        draw.text((540, 1262), "LUNAR TEXTURE  /  NASA SCIENTIFIC VISUALIZATION STUDIO",
                  font=font(23, 500), fill=PALE, anchor="mm")

    temporary = path.with_suffix(".tmp.png")
    try:
        poster.convert("RGB").save(temporary)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return MediaAsset(
        segment_id=segment_id, path=path, kind="still", query="lunar phase educational illustration",
        credit=MediaCredit(
            provider="original", asset_id=f"lunar-{segment_id}", creator="AutoTube",
            license_name="Original illustration",
            modifications="Original diagram animated with a slow push and transitions.",
        ),
        additional_credits=[MediaCredit(
            provider="nasa-svs", asset_id="4720-color-2k", creator="NASA Scientific Visualization Studio",
            source_url="https://svs.gsfc.nasa.gov/4720/",
            license_name="NASA media usage guidelines",
            license_url="https://www.nasa.gov/nasa-brand-center/images-and-media/",
            modifications="Lunar color map reprojected onto a sphere and shaded for each phase.",
        )],
    )


def original_shot(segment_id: str, keywords: list[str], path: Path, *, variant: int = 0) -> MediaAsset:
    """Draw an abstract interstitial when a scene has no cleared visual."""
    from hashlib import sha256
    from textwrap import wrap

    query = next((" ".join(value.split())[:80] for value in keywords if value.strip()), "")
    digest = sha256(f"{segment_id}:{variant}:{query}".encode()).digest()
    accents = (BLUE, AMBER, "#a7eacb", "#eab4ed")
    accent = accents[digest[0] % len(accents)]
    poster = background(digest[1])
    draw = ImageDraw.Draw(poster)
    for index in range(8):
        radius = 110 + 36 * index
        start = digest[index + 2] + 15 * index
        draw.arc((540-radius, 725-radius, 540+radius, 725+radius), start, start+242, fill=accent, width=3)
        angle = radians(start)
        x, y = 540 + radius * cos(angle), 725 + radius * sin(angle)
        draw.ellipse((x-6, y-6, x+6, y+6), fill=INK)
    draw.ellipse((506, 691, 574, 759), fill=accent)
    for i, line in enumerate(wrap(query.upper(), width=22)[:4]):
        draw.text((540, 1050 + 62*i), line, font=font(54, 620), fill=INK, anchor="mm")
    temporary = path.with_suffix(".tmp.png")
    try:
        poster.convert("RGB").save(temporary)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return MediaAsset(
        segment_id=segment_id, path=path, query=query, kind="still",
        credit=MediaCredit(
            provider="original", asset_id=f"interstitial-{digest.hex()[:20]}",
            title=query or "Abstract interstitial", creator="AutoTube",
            license_name="Original illustration", commercial_use=True,
            modifications="Drawn locally with Pillow and animated with FFmpeg pan, zoom, and transitions.",
        ),
    )
