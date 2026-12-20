"""Images: the item's own poster (downloaded and resized per platform) and the 1080x1080 title card.

Pillow only. Every failure raises PosterError so the caller can post text-only instead.
"""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

import requests
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

from .config import Config, redact
from .models import Item

log = logging.getLogger("techpulse_poster")

SIZE = 1080
MAX_BYTES = 8 * 1024 * 1024
STANDARD_MAX_BYTES = 5 * 1024 * 1024  # Telegram photo / Discord / LinkedIn / Mastodon: safe everywhere
SMALL_MAX_BYTES = 950_000  # Bluesky blob limit is 1,000,000 bytes
IG_MIN_RATIO, IG_MAX_RATIO = 0.8, 1.91  # Instagram feed: 4:5 portrait up to 1.91:1 landscape


class PosterError(Exception):
    """The poster could not be downloaded or used: post without it."""


@dataclass
class PosterSet:
    source_url: str
    standard: Path
    small: Path
    width: int
    height: int
    small_width: int
    small_height: int
    original: Image.Image


def _flatten(image: Image.Image) -> Image.Image:
    image = ImageOps.exif_transpose(image)
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, (255, 255, 255))
        canvas.paste(rgba, mask=rgba.split()[-1])
        return canvas
    return image.convert("RGB")


def download_image(url: str, session: requests.Session, max_bytes: int, timeout: float) -> Image.Image:
    try:
        resp = session.get(url, timeout=timeout, stream=True)
    except requests.RequestException as exc:
        raise PosterError(redact(f"poster download failed: {exc}")) from exc
    try:
        if resp.status_code != 200:
            raise PosterError(f"poster download failed: HTTP {resp.status_code}")
        ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        binary = ("application/octet-stream", "binary/octet-stream")
        if ctype and not ctype.startswith("image/") and ctype not in binary:
            raise PosterError(f"poster link is a {ctype or 'web'} page, not an image: use a direct image link")
        data = resp.raw.read(max_bytes + 1, decode_content=True)
    except PosterError:
        raise
    except Exception as exc:
        raise PosterError(redact(f"poster download failed: {exc!r}")) from exc
    finally:
        resp.close()
    if len(data) > max_bytes:
        raise PosterError(f"poster is larger than {max_bytes // (1024 * 1024)} MB")
    if not data:
        raise PosterError("poster download was empty")
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
        image = _flatten(image)
    except Exception as exc:  # not an image, truncated, decompression bomb, unsupported format
        raise PosterError(f"poster is not a readable image ({exc.__class__.__name__})") from exc
    if min(image.size) < 50:
        raise PosterError(f"poster is too small ({image.width}x{image.height})")
    return image


def save_jpeg_under(image: Image.Image, path: Path, max_bytes: int, max_side: int) -> tuple[int, int]:
    """Save as JPEG no larger than max_bytes, shrinking quality and then size as needed."""
    work = image.copy()
    work.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    for _ in range(6):
        for quality in (90, 84, 76, 68, 60, 50):
            work.save(path, "JPEG", quality=quality, optimize=True, progressive=True)
            if path.stat().st_size <= max_bytes:
                return work.size
        work = work.resize((max(1, int(work.width * 0.8)), max(1, int(work.height * 0.8))), Image.Resampling.LANCZOS)
    raise PosterError("poster could not be compressed small enough")


def instagram_fit(image: Image.Image) -> Image.Image:
    """Resize to 1080 wide; pad posters outside Instagram's 4:5 .. 1.91:1 range on a blurred backdrop."""
    ratio = image.width / image.height
    if IG_MIN_RATIO <= ratio <= IG_MAX_RATIO:
        return image.resize((SIZE, max(1, round(SIZE / ratio))), Image.Resampling.LANCZOS)
    canvas = (SIZE, 1350) if ratio < IG_MIN_RATIO else (SIZE, 566)
    backdrop = ImageOps.fit(image, canvas, Image.Resampling.LANCZOS).filter(ImageFilter.GaussianBlur(40))
    backdrop = ImageEnhance.Brightness(backdrop).enhance(0.55)
    front = ImageOps.contain(image, canvas, Image.Resampling.LANCZOS)
    backdrop.paste(front, ((canvas[0] - front.width) // 2, (canvas[1] - front.height) // 2))
    return backdrop


def prepare_poster(item: Item, cfg: Config, session: requests.Session, work_dir: Path) -> PosterSet:
    if not item.image_url:
        raise PosterError("item has no poster")
    max_mb = float(cfg.get("poster.max_download_mb", 15))
    image = download_image(item.image_url, session, int(max_mb * 1024 * 1024), float(cfg.get("poster.timeout", 20)))
    work_dir.mkdir(parents=True, exist_ok=True)
    standard, small = work_dir / f"{item.id}-poster.jpg", work_dir / f"{item.id}-poster-small.jpg"
    width, height = save_jpeg_under(image, standard, STANDARD_MAX_BYTES, 2048)
    small_w, small_h = save_jpeg_under(image, small, SMALL_MAX_BYTES, 1600)
    log.info("poster ready: %dx%d (%d KB), small %d KB", width, height, standard.stat().st_size // 1024,
             small.stat().st_size // 1024)
    return PosterSet(item.image_url, standard, small, width, height, small_w, small_h, image)


def make_instagram_image(item: Item, cfg: Config, poster: PosterSet | None, now: datetime | None = None) -> Path:
    """The item's poster fitted for Instagram, or the generated title card when there is no poster."""
    if poster is None:
        return make_card(item, cfg, now=now)
    out_dir = cfg.root / "docs" / "cards"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{item.id}.jpg"
    save_jpeg_under(instagram_fit(poster.original), path, MAX_BYTES, 1350)
    return path


MARGIN = 84
BOLD_FONTS = ("DejaVuSans-Bold.ttf", "arialbd.ttf", "segoeuib.ttf", "Arial Bold.ttf", "LiberationSans-Bold.ttf")
REGULAR_FONTS = ("DejaVuSans.ttf", "arial.ttf", "segoeui.ttf", "Arial.ttf", "LiberationSans-Regular.ttf")

Font = ImageFont.FreeTypeFont | ImageFont.ImageFont


def _font(size: int, bold: bool) -> Font:
    for name in BOLD_FONTS if bold else REGULAR_FONTS:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def _rgb(hex_color: str) -> tuple[int, int, int]:
    value = hex_color.lstrip("#")
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


def _card_text(text: str) -> str:
    """Drop emoji/astral characters most fonts cannot draw."""
    return "".join(ch for ch in text if ord(ch) < 0x10000 and ch not in "").strip()


def _wrap(draw: ImageDraw.ImageDraw, text: str, font: Font, width: int) -> list[str]:
    lines: list[str] = []
    current = ""
    for word in text.split():
        candidate = f"{current} {word}".strip()
        if draw.textlength(candidate, font=font) <= width:
            current = candidate
            continue
        if current:
            lines.append(current)
        while draw.textlength(word, font=font) > width and len(word) > 1:  # very long word
            cut = len(word)
            while cut > 1 and draw.textlength(word[:cut], font=font) > width:
                cut -= 1
            lines.append(word[:cut])
            word = word[cut:]
        current = word
    if current:
        lines.append(current)
    return lines


def _gradient(color: tuple[int, int, int], accent: tuple[int, int, int]) -> Image.Image:
    dark = tuple(int(c * 0.35) for c in color)
    base = Image.new("RGB", (SIZE, SIZE), dark)
    vertical = Image.linear_gradient("L").resize((SIZE, SIZE))
    mask = Image.blend(vertical, vertical.transpose(Image.Transpose.ROTATE_90), 0.5)  # diagonal
    base = Image.composite(Image.new("RGB", (SIZE, SIZE), color), base, mask)
    glow = Image.radial_gradient("L").resize((SIZE, SIZE))
    glow = ImageOps.invert(glow).point(lambda v: int(v * 0.35))
    return Image.composite(Image.new("RGB", (SIZE, SIZE), accent), base, glow)


def _background_photo(url: str, session: requests.Session, tint: tuple[int, int, int]) -> Image.Image | None:
    try:
        resp = session.get(url, timeout=10, stream=True)
        if resp.status_code != 200:
            return None
        data = resp.raw.read(MAX_BYTES + 1, decode_content=True)
        if len(data) > MAX_BYTES:
            return None
        photo = Image.open(io.BytesIO(data)).convert("RGB")
    except Exception as exc:
        log.info("card background image skipped: %s", redact(exc))
        return None
    photo = ImageOps.fit(photo, (SIZE, SIZE), method=Image.Resampling.LANCZOS)
    photo = ImageEnhance.Brightness(photo).enhance(0.45)
    return Image.blend(photo, Image.new("RGB", (SIZE, SIZE), tint), 0.35)


def make_card(
    item: Item,
    cfg: Config,
    out_dir: Path | None = None,
    *,
    fetch_image: bool = False,
    session: requests.Session | None = None,
    now: datetime | None = None,
) -> Path:
    brand = cfg.brand
    color, accent = _rgb(brand.get("color", "#4F46E5")), _rgb(brand.get("accent", "#22D3EE"))
    out_dir = out_dir or cfg.root / "docs" / "cards"
    out_dir.mkdir(parents=True, exist_ok=True)

    image = None
    if fetch_image and item.image_url and session is not None:
        image = _background_photo(item.image_url, session, tuple(int(c * 0.4) for c in color))
    image = image or _gradient(color, accent)
    draw = ImageDraw.Draw(image)
    width = SIZE - 2 * MARGIN
    white, soft = (255, 255, 255), (220, 226, 255)

    # header: brand pill + rank label
    pill_font = _font(30, bold=True)
    name = _card_text(str(brand.get("name", "TechPulse"))).upper()
    pill_w = int(draw.textlength(name, font=pill_font)) + 48
    draw.rounded_rectangle((MARGIN, MARGIN, MARGIN + pill_w, MARGIN + 60), radius=30, fill=accent)
    draw.text((MARGIN + 24, MARGIN + 13), name, font=pill_font, fill=(10, 12, 40))
    top_n = int(cfg.get("source.top_n", 3))
    label = f"TOP PICK #{item.rank}" if item.rank <= top_n else "BONUS PICK"
    label_font = _font(30, bold=True)
    draw.text(
        (SIZE - MARGIN - draw.textlength(label, font=label_font), MARGIN + 13), label, font=label_font, fill=white
    )

    # title: largest size that fits in 6 lines
    title = _card_text(item.title) or "TechPulse update"
    box_top, box_bottom = 230, 780
    size, lines, font = 88, [], _font(88, bold=True)
    while size >= 40:
        font = _font(size, bold=True)
        lines = _wrap(draw, title, font, width)
        if len(lines) <= 6 and len(lines) * int(size * 1.18) <= box_bottom - box_top:
            break
        size -= 4
    lines = lines[:6]
    y = box_top
    for line in lines:
        draw.text((MARGIN, y), line, font=font, fill=white)
        y += int(size * 1.18)

    # summary teaser (2 lines) when there is room
    summary = _card_text(item.summary)
    if summary and y < box_bottom - 60:
        small = _font(34, bold=False)
        teaser = _wrap(draw, summary, small, width)[:2]
        if teaser and len(_wrap(draw, summary, small, width)) > 2:
            teaser[-1] = teaser[-1].rstrip(" .,") + "…"
        y += 24
        for line in teaser:
            draw.text((MARGIN, y), line, font=small, fill=soft)
            y += 46

    # footer: brand + date / tagline / site, each on its own line so nothing can overlap
    draw.rectangle((MARGIN, 860, MARGIN + 120, 868), fill=accent)
    footer_font = _font(40, bold=True)
    sub_font = _font(28, bold=False)
    draw.text((MARGIN, 888), _card_text(str(brand.get("name", "TechPulse"))), font=footer_font, fill=white)
    stamp = (now or datetime.now(UTC)).astimezone(cfg.tz()).strftime("%d %b %Y")
    draw.text((SIZE - MARGIN - draw.textlength(stamp, font=sub_font), 898), stamp, font=sub_font, fill=soft)
    tagline = _card_text(str(brand.get("tagline") or "For student builders"))
    tagline_lines = _wrap(draw, tagline, sub_font, width)
    draw.text((MARGIN, 942), tagline_lines[0] if tagline_lines else "", font=sub_font, fill=soft)
    site = urlparse(str(brand.get("site_url") or "")).netloc
    if site:
        draw.text((MARGIN, 984), site, font=sub_font, fill=accent)

    path = out_dir / f"{item.id}.jpg"
    quality = 90
    while True:
        image.save(path, "JPEG", quality=quality, optimize=True, progressive=True)
        if path.stat().st_size <= MAX_BYTES or quality <= 40:
            break
        quality -= 10
    log.info("card written: %s (%d KB)", path.relative_to(cfg.root) if path.is_relative_to(cfg.root) else path,
             path.stat().st_size // 1024)
    return path
