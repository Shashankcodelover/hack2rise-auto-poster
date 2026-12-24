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
from .facts import build_facts
from .models import Item

log = logging.getLogger("hack2rise_poster")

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
    if image.mode.startswith("I"):  # 16-bit greyscale: scale to 8 bits
        image = image.convert("I").point(lambda v: v * (1 / 256)).convert("L")
    return image if image.mode == "RGB" else image.convert("RGB")  # palette, CMYK, grey: JPEG needs RGB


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


FONT_DIR = Path(__file__).resolve().parent / "fonts"
# (bundled file, variation weight or None, system fallbacks). Bundled OFL fonts keep the card identical everywhere.
FONTS: dict[str, tuple[str, int | None, tuple[str, ...]]] = {
    "heavy": ("Gabarito-Variable.ttf", 900, ("DejaVuSans-Bold.ttf", "arialbd.ttf", "LiberationSans-Bold.ttf")),
    "bold": ("Gabarito-Variable.ttf", 700, ("DejaVuSans-Bold.ttf", "arialbd.ttf", "LiberationSans-Bold.ttf")),
    "display": ("Newsreader-Variable.ttf", 600, ("DejaVuSerif-Bold.ttf", "georgiab.ttf", "DejaVuSans-Bold.ttf")),
    "sans": ("IBMPlexSans-Regular.ttf", None, ("DejaVuSans.ttf", "arial.ttf", "LiberationSans-Regular.ttf")),
    "sans_bold": ("IBMPlexSans-SemiBold.ttf", None, ("DejaVuSans-Bold.ttf", "arialbd.ttf")),
    "mono": ("IBMPlexMono-SemiBold.ttf", None, ("DejaVuSansMono-Bold.ttf", "courbd.ttf", "DejaVuSans-Bold.ttf")),
}
OUTER = 44  # ink frame around the ticket
PAD = 64  # inside the ticket
STUB_TOP = 846  # perforation line; below it is the ticket stub

Font = ImageFont.FreeTypeFont | ImageFont.ImageFont


def _font(role: str, size: int) -> Font:
    bundled, weight, fallbacks = FONTS[role]
    try:
        font = ImageFont.truetype(str(FONT_DIR / bundled), size)
        if weight is not None:
            axes = font.get_variation_axes()
            font.set_variation_by_axes([
                weight if a.get("name") == b"Weight" else min(max(size, a["minimum"]), a["maximum"]) for a in axes
            ])
        return font
    except (OSError, ValueError):
        pass
    for name in fallbacks:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def _rgb(hex_color: str) -> tuple[int, int, int]:
    value = hex_color.lstrip("#")
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


def _mix(a: tuple[int, int, int], b: tuple[int, int, int], share_of_b: float) -> tuple[int, int, int]:
    return tuple(round(x + (y - x) * share_of_b) for x, y in zip(a, b, strict=True))  # type: ignore[return-value]


def _card_text(text: str) -> str:
    """Drop emoji/astral characters most fonts cannot draw."""
    return " ".join("".join(ch for ch in text if ord(ch) < 0x10000 and ch not in "️‍​").split())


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


def _fit_line(draw: ImageDraw.ImageDraw, text: str, font: Font, width: int) -> str:
    if draw.textlength(text, font=font) <= width:
        return text
    while text and draw.textlength(text + "…", font=font) > width:
        text = text[:-1]
    return text.rstrip(" ,·-") + "…"


def _spaced(text: str) -> str:
    return " ".join(text.upper())


def _stamp(text: str, ink: tuple[int, int, int], paper: tuple[int, int, int]) -> Image.Image:
    """A rubber-stamp label: rounded double outline, mono capitals, tilted a little."""
    font = _font("mono", 30)
    probe = ImageDraw.Draw(Image.new("L", (1, 1)))
    width = int(probe.textlength(text, font=font)) + 64
    layer = Image.new("RGBA", (width, 92), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    draw.rounded_rectangle((3, 3, width - 4, 88), radius=14, outline=ink + (235,), width=5)
    draw.rounded_rectangle((13, 13, width - 14, 78), radius=8, outline=ink + (200,), width=2)
    draw.text((width // 2, 46), text, font=font, fill=ink + (240,), anchor="mm")
    return layer.rotate(3, resample=Image.Resampling.BICUBIC, expand=True)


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
    photo = ImageEnhance.Brightness(photo).enhance(0.45).filter(ImageFilter.GaussianBlur(6))
    return Image.blend(photo, Image.new("RGB", (SIZE, SIZE), tint), 0.55)


def make_card(
    item: Item,
    cfg: Config,
    out_dir: Path | None = None,
    *,
    fetch_image: bool = False,
    session: requests.Session | None = None,
    now: datetime | None = None,
) -> Path:
    """The 1080x1080 card used on Instagram when an item has no poster of its own.

    card.theme in config.yaml picks the look: "vibrant" (default; bright, student-friendly) or "ticket"
    (the calm paper-ticket look). Unknown values fall back to vibrant.
    """
    now = now or datetime.now(UTC)
    facts = build_facts(item, now, cfg.tz())
    out_dir = out_dir or cfg.root / "docs" / "cards"
    out_dir.mkdir(parents=True, exist_ok=True)
    theme = str(cfg.get("card.theme", "vibrant") or "vibrant").strip().lower()
    draw_card = _ticket_card if theme == "ticket" else _vibrant_card
    photo = None
    if fetch_image and item.image_url and session is not None:
        tint = _rgb(cfg.brand.get("ink") or "#141413") if theme == "ticket" else _rgb(_card_colors(cfg)["bg"])
        photo = _background_photo(item.image_url, session, tint)
    image = draw_card(item, cfg, facts, now, photo)

    path = out_dir / f"{item.id}.jpg"
    quality = 92
    while True:
        image.save(path, "JPEG", quality=quality, optimize=True, progressive=True)
        if path.stat().st_size <= MAX_BYTES or quality <= 40:
            break
        quality -= 10
    log.info("card written: %s (%d KB)", path.relative_to(cfg.root) if path.is_relative_to(cfg.root) else path,
             path.stat().st_size // 1024)
    return path


def _ticket_card(item: Item, cfg: Config, facts, now: datetime, photo: Image.Image | None) -> Image.Image:
    """Event ticket in the paper look: paper ticket on an ink frame, serif title,
    mono fact labels, a rust stamp for the deadline, and the brand on the tear-off stub."""
    brand = cfg.brand
    paper = _rgb(brand.get("color") or "#FAF9F5")
    ink = _rgb(brand.get("ink") or "#141413")
    accent = _rgb(brand.get("accent") or "#B4532A")
    muted = _mix(ink, paper, 0.42)
    rule = _mix(ink, paper, 0.8)
    image = photo or Image.new("RGB", (SIZE, SIZE), ink)
    draw = ImageDraw.Draw(image)

    # the ticket, with half-circle notches at the perforation
    left, top, right, bottom = OUTER, OUTER, SIZE - OUTER, SIZE - OUTER
    draw.rounded_rectangle((left, top, right, bottom), radius=28, fill=paper)
    notch = 26
    for x in (left, right):
        draw.ellipse((x - notch, STUB_TOP - notch, x + notch, STUB_TOP + notch), fill=ink)
    for x in range(left + notch + 18, right - notch - 18, 26):
        draw.line((x, STUB_TOP, x + 12, STUB_TOP), fill=rule, width=3)
    x0, width = left + PAD, right - left - 2 * PAD

    # header: brand in spaced mono, pick label on the right, a hairline under both
    mono_small = _font("mono", 26)
    name = _card_text(str(brand.get("name") or "Hack2Rise"))
    draw.text((x0, top + 52), _spaced(name), font=mono_small, fill=ink)
    top_n = int(cfg.get("source.top_n", 3))
    label = f"PICK #{item.rank}" if item.rank <= top_n else "BONUS PICK"
    draw.text((right - PAD, top + 52), label, font=mono_small, fill=accent, anchor="ra")
    draw.line((x0, top + 104, right - PAD, top + 104), fill=ink, width=2)

    # stamp (events only): the countdown is the most useful thing a student can see at a glance
    stamp_text = ""
    if facts.deadline_short:
        stamp_text = "CLOSING SOON" if facts.urgent else facts.deadline_short.upper()
    stamp_text = _fit_line(draw, stamp_text, _font("mono", 30), 520)
    stamp = _stamp(stamp_text, accent, paper) if stamp_text else None

    # facts table (mono labels, sans values); at most 4 rows so the title keeps its room
    rows = [
        ("CLOSES", facts.deadline and facts.deadline.replace(" (", " · ").rstrip(")")),
        ("EVENT", facts.when),
        ("PRIZE", facts.prize),
        ("WHERE", facts.where),
        ("TEAM", facts.team),
        ("BY", facts.organizer),
    ]
    rows = [(k, _card_text(v)) for k, v in rows if v][:4]
    label_font, value_font = _font("mono", 24), _font("sans", 32)
    row_h = 58
    facts_h = len(rows) * row_h + (24 if rows else 0)

    # title: the largest serif size that fits the space left above the facts
    title = _card_text(item.title) or "Hack2Rise pick"
    title_top = top + 140 + (stamp.height + 6 if stamp else 0)
    title_bottom = STUB_TOP - 40 - facts_h
    size, lines, font = 96, [], _font("display", 96)
    while size >= 44:
        font = _font("display", size)
        lines = _wrap(draw, title, font, width)
        if len(lines) * int(size * 1.12) <= title_bottom - title_top:
            break
        size -= 4
    line_h = int(size * 1.12)
    max_lines = max(1, (title_bottom - title_top) // line_h)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = _fit_line(draw, lines[-1] + " …", font, width)
    y = title_top
    for line in lines:
        draw.text((x0, y), line, font=font, fill=ink)
        y += line_h

    # summary teaser only when there are no facts (news, tools, credits)
    summary = _card_text(item.summary)
    if not rows and summary and y + 40 < STUB_TOP - 60:
        small = _font("sans", 34)
        teaser = _wrap(draw, summary, small, width)
        room = max(0, (STUB_TOP - 50 - (y + 28)) // 48)
        shown = teaser[: min(3, room)]
        if shown and len(teaser) > len(shown):
            shown[-1] = _fit_line(draw, shown[-1] + " …", small, width)
        y += 28
        for line in shown:
            draw.text((x0, y), line, font=small, fill=muted)
            y += 48

    if rows:
        y = STUB_TOP - 36 - len(rows) * row_h
        draw.line((x0, y - 12, right - PAD, y - 12), fill=rule, width=2)
        for key, value in rows:
            draw.text((x0, y + 14), key, font=label_font, fill=accent)
            draw.text((x0 + 150, y + 6), _fit_line(draw, value, value_font, width - 150), font=value_font, fill=ink)
            y += row_h

    if stamp:
        image.paste(stamp, (x0 - 10, top + 128), stamp)

    # stub: brand, tagline, site, date
    stub_y = STUB_TOP + 34
    draw.text((x0, stub_y), name, font=_font("display", 44), fill=ink)
    stamp_date = now.astimezone(cfg.tz()).strftime("%d %b %Y").upper()
    draw.text((right - PAD, stub_y + 12), stamp_date, font=mono_small, fill=muted, anchor="ra")
    tagline = _card_text(str(brand.get("tagline") or "For student builders"))
    sub = _font("sans", 26)
    draw.text((x0, stub_y + 62), _fit_line(draw, tagline, sub, width), font=sub, fill=muted)
    site = urlparse(str(brand.get("site_url") or "")).netloc
    hashtags = " ".join(f"#{t}" for t in (brand.get("hashtags") or [])[:2])
    foot = "  ·  ".join(b for b in (site, hashtags) if b)
    if foot:
        draw.text((x0, stub_y + 100), _fit_line(draw, foot, _font("sans_bold", 24), width), font=_font("sans_bold", 24),
                  fill=accent)

    return image


# ---------------------------------------------------------------- vibrant theme

VIBRANT = {"bg": "#15123A", "bg2": "#3B1E8C", "accent": "#FF7A1A", "pop": "#FF3D7F", "text": "#FFFFFF"}


_GLYPHS: dict[tuple, bool] = {}


def _has_glyph(font: Font, ch: str) -> bool:
    """True when the font draws ch itself (not its empty 'missing glyph' box). Gabarito has no ₹, for one."""
    key = (getattr(font, "path", None), getattr(font, "size", None), ch)
    if key not in _GLYPHS:
        if ch.isspace():
            _GLYPHS[key] = True
        else:
            try:
                mask, missing = font.getmask(ch), font.getmask("\U0010fffd")
                _GLYPHS[key] = (mask.size, bytes(mask)) != (missing.size, bytes(missing))
            except Exception:
                _GLYPHS[key] = True
    return _GLYPHS[key]


def _draw_mixed(draw: ImageDraw.ImageDraw, xy: tuple[int, int], text: str, font: Font, fill, anchor: str = "la"):
    """Draw left-anchored text, taking any character the font lacks from IBM Plex Sans at the same size."""
    if all(_has_glyph(font, ch) for ch in text):
        draw.text(xy, text, font=font, fill=fill, anchor=anchor)
        return
    fallback = _font("sans_bold", int(getattr(font, "size", 32)))
    x, y = xy
    run, run_font = "", font
    for ch in text + "\0":
        want = font if ch == "\0" or _has_glyph(font, ch) else fallback
        if ch != "\0" and want is run_font:
            run += ch
            continue
        if run:
            draw.text((x, y), run, font=run_font, fill=fill, anchor=anchor)
            x += int(draw.textlength(run, font=run_font))
        run, run_font = ch, want


def _card_colors(cfg: Config) -> dict[str, str]:
    """Vibrant palette: card.colors in config.yaml over the defaults; a bad hex value keeps the default."""
    colors = dict(VIBRANT)
    for key, value in (cfg.get("card.colors", {}) or {}).items():
        text = str(value or "").strip()
        if key in colors and len(text.lstrip("#")) == 6:
            try:
                _rgb(text)
            except ValueError:
                continue
            colors[key] = text
    return colors


def _gradient(size: int, top_left: tuple[int, int, int], bottom_right: tuple[int, int, int]) -> Image.Image:
    """Diagonal two-colour gradient (built small and scaled up: fast and smooth)."""
    small = 64
    ramp = Image.new("RGB", (small, small))
    pixels = [
        _mix(top_left, bottom_right, (x + y) / (2 * (small - 1))) for y in range(small) for x in range(small)
    ]
    ramp.putdata(pixels)
    return ramp.resize((size, size), Image.Resampling.BICUBIC)


def _glow(image: Image.Image, center: tuple[int, int], radius: int, color: tuple[int, int, int], alpha: int) -> None:
    layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
    ImageDraw.Draw(layer).ellipse(
        (center[0] - radius, center[1] - radius, center[0] + radius, center[1] + radius), fill=color + (alpha,)
    )
    layer = layer.filter(ImageFilter.GaussianBlur(radius // 2))
    image.alpha_composite(layer)


def _sunrise(draw: ImageDraw.ImageDraw, x: int, y: int, size: int, color: tuple[int, int, int]) -> None:
    """Small rising-sun mark: a half disc on a line with three rays (drawn, so no image asset is needed)."""
    r = size // 2
    cx, base = x + r, y + size
    draw.pieslice((cx - r + 6, base - r + 6, cx + r - 6, base + r - 6), 180, 360, fill=color)
    draw.line((x, base, x + size, base), fill=color, width=4)
    for dx, dy in ((0, -1), (-0.72, -0.72), (0.72, -0.72)):
        draw.line((cx + dx * (r + 2), base + dy * (r + 2) - 2, cx + dx * (r + 12), base + dy * (r + 12) - 2),
                  fill=color, width=4)


def _pill(draw: ImageDraw.ImageDraw, xy: tuple[int, int], text: str, font: Font, fill, color, pad=(26, 14)) -> int:
    """A rounded label; returns its right edge."""
    x, y = xy
    width = int(draw.textlength(text, font=font))
    height = font.size if hasattr(font, "size") else 24
    box = (x, y, x + width + 2 * pad[0], y + height + 2 * pad[1])
    draw.rounded_rectangle(box, radius=(box[3] - box[1]) // 2, fill=fill)
    draw.text((x + pad[0], (box[1] + box[3]) // 2), text, font=font, fill=color, anchor="lm")
    return box[2]


def _clock(draw: ImageDraw.ImageDraw, cx: int, cy: int, r: int, color) -> None:
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=color, width=4)
    draw.line((cx, cy, cx, cy - r + 7), fill=color, width=4)
    draw.line((cx, cy, cx + r - 8, cy), fill=color, width=4)


def _vibrant_card(item: Item, cfg: Config, facts, now: datetime, photo: Image.Image | None) -> Image.Image:
    """Bright, student-friendly card: night-sky gradient with saffron and pink glows, a sunrise mark,
    a big heavy title, a deadline badge and glassy fact tiles, and the call to action as a white bar."""
    brand = cfg.brand
    pal = {k: _rgb(v) for k, v in _card_colors(cfg).items()}
    bg, bg2, accent, pop, text = pal["bg"], pal["bg2"], pal["accent"], pal["pop"], pal["text"]
    soft = _mix(text, bg, 0.3)

    base = _gradient(SIZE, bg, bg2)
    if photo is not None:
        base = Image.blend(photo, base, 0.55)
    image = base.convert("RGBA")
    _glow(image, (SIZE - 120, 90), 330, accent, 150)
    _glow(image, (60, SIZE - 120), 300, pop, 120)
    _glow(image, (SIZE // 2, SIZE // 2), 260, bg2, 90)
    image = image.convert("RGB")  # an RGBA draw on an RGB image blends translucent fills
    dots = ImageDraw.Draw(image, "RGBA")
    for gx in range(40, SIZE, 44):
        for gy in range(40, SIZE, 44):
            dots.ellipse((gx - 1, gy - 1, gx + 1, gy + 1), fill=text + (26,))
    draw = ImageDraw.Draw(image, "RGBA")
    margin = 72
    x0, width = margin, SIZE - 2 * margin

    # header: sunrise mark + brand, pick chip on the right
    name = _card_text(str(brand.get("name") or "Hack2Rise"))
    _sunrise(draw, x0, 70, 44, accent)
    draw.text((x0 + 62, 96), name, font=_font("heavy", 40), fill=text, anchor="ls")
    top_n = int(cfg.get("source.top_n", 3))
    label = f"PICK #{item.rank}" if item.rank <= top_n else "BONUS PICK"
    chip_font = _font("bold", 26)
    chip_w = int(draw.textlength(label, font=chip_font)) + 44
    _pill(draw, (SIZE - margin - chip_w, 62), label, chip_font, text + (36,), text, pad=(22, 12))

    # deadline badge: the countdown is the first thing a student should read
    y = 160
    if facts.deadline_short:
        urgent = bool(facts.urgent)
        badge = "CLOSING SOON" if urgent else facts.deadline_short.upper()
        badge_font = _font("heavy", 34)
        badge = _fit_line(draw, badge, badge_font, width - 120)
        bw = int(draw.textlength(badge, font=badge_font))
        box = (x0, y, x0 + bw + 112, y + 68)
        draw.rounded_rectangle((box[0] + 4, box[1] + 8, box[2] + 4, box[3] + 8), radius=34, fill=(0, 0, 0, 70))
        draw.rounded_rectangle(box, radius=34, fill=(pop if urgent else accent) + (255,))
        draw.rounded_rectangle((box[0] + 10, box[1] + 6, box[2] - 10, box[1] + 30), radius=14,
                               fill=(255, 255, 255, 46))  # glossy highlight
        _clock(draw, x0 + 44, y + 34, 16, bg)
        draw.text((x0 + 76, y + 34), badge, font=badge_font, fill=bg, anchor="lm")
        y = box[3] + 34
    else:
        y += 10

    # fact tiles (2 columns, at most 4) sit above the footer; the title takes whatever is left
    tiles = [
        ("PRIZE", facts.prize),
        ("EVENT", facts.when),
        ("WHERE", facts.where),
        ("TEAM", facts.team),
        ("BY", facts.organizer),
        ("CLOSES", facts.deadline and facts.deadline.split(" (")[0]),
    ]
    tiles = [(k, _card_text(v)) for k, v in tiles if v]
    footer_top = SIZE - 196
    tile_h, gap = 112, 18
    tile_w = (width - gap) // 2
    label_font, value_font = _font("bold", 24), _font("bold", 36)

    def fits(tile: tuple[str, str]) -> bool:
        return draw.textlength(tile[1], font=value_font) <= tile_w - 48

    # two rows at most: pairs side by side; a value too long for half a row gets the whole row
    tile_rows: list[list[tuple[str, str]]] = []
    queue = list(tiles)
    while queue and len(tile_rows) < 2:
        first = queue.pop(0)
        if fits(first) and queue and fits(queue[0]):
            tile_rows.append([first, queue.pop(0)])
        else:
            tile_rows.append([first])
    tiles_top = footer_top - 30 - len(tile_rows) * (tile_h + gap) + (gap if tile_rows else 0)

    # title: the largest heavy size that fits
    title = _card_text(item.title) or "Hack2Rise pick"
    title_bottom = (tiles_top - 34) if tile_rows else footer_top - 40
    size, lines, font = 112, [], _font("heavy", 112)
    while size >= 46:
        font = _font("heavy", size)
        lines = _wrap(draw, title, font, width)
        if len(lines) * int(size * 1.06) <= title_bottom - y:
            break
        size -= 4
    line_h = int(size * 1.06)
    max_lines = max(1, (title_bottom - y) // line_h)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = _fit_line(draw, lines[-1] + " …", font, width)
    for line in lines:
        _draw_mixed(draw, (x0 + 3, y + 4), line, font, (0, 0, 0, 90))  # soft drop shadow
        _draw_mixed(draw, (x0, y), line, font, text)
        y += line_h

    # summary teaser when there are no facts (news, tools, credits)
    summary = _card_text(item.summary)
    if not tile_rows and summary and y + 60 < footer_top - 40:
        small = _font("sans", 34)
        teaser = _wrap(draw, summary, small, width)
        room = max(0, (footer_top - 50 - (y + 36)) // 48)
        shown = teaser[: min(3, room)]
        if shown and len(teaser) > len(shown):
            shown[-1] = _fit_line(draw, shown[-1] + " …", small, width)
        y += 36
        for line in shown:
            draw.text((x0, y), line, font=small, fill=soft)
            y += 48

    for r, row in enumerate(tile_rows):
        ty = tiles_top + r * (tile_h + gap)
        tw = (width - gap * (len(row) - 1)) // len(row)
        for c, (key, value) in enumerate(row):
            tx = x0 + c * (tw + gap)
            draw.rounded_rectangle((tx, ty, tx + tw, ty + tile_h), radius=22, fill=text + (30,),
                                   outline=text + (60,), width=2)
            draw.rounded_rectangle((tx + 22, ty + 24, tx + 30, ty + 50), radius=4, fill=accent)
            draw.text((tx + 44, ty + 37), key, font=label_font, fill=accent, anchor="lm")
            _draw_mixed(draw, (tx + 24, ty + 82), _fit_line(draw, value, value_font, tw - 48), value_font, text, "lm")

    # footer: call to action on a white bar, site and hashtags under it
    cta = _card_text(str(brand.get("cta") if facts.deadline or facts.when else brand.get("tagline") or ""))
    bar = (x0, footer_top, SIZE - margin, footer_top + 84)
    draw.rounded_rectangle((bar[0] + 4, bar[1] + 8, bar[2] + 4, bar[3] + 8), radius=26, fill=(0, 0, 0, 70))
    draw.rounded_rectangle(bar, radius=26, fill=text + (255,))
    arrow = 64
    draw.ellipse((bar[2] - arrow - 10, bar[1] + 10, bar[2] - 10, bar[3] - 10), fill=accent)
    ax, ay = bar[2] - 10 - arrow // 2, (bar[1] + bar[3]) // 2
    draw.line((ax - 14, ay, ax + 12, ay), fill=text, width=6)
    draw.line((ax + 2, ay - 11, ax + 13, ay), fill=text, width=6)
    draw.line((ax + 2, ay + 11, ax + 13, ay), fill=text, width=6)
    if cta:
        room = bar[2] - bar[0] - arrow - 60
        cta_size = 32
        while cta_size > 24 and draw.textlength(cta, font=_font("bold", cta_size)) > room:
            cta_size -= 2
        cta_font = _font("bold", cta_size)
        _draw_mixed(draw, (bar[0] + 30, ay), _fit_line(draw, cta, cta_font, bar[2] - bar[0] - arrow - 60), cta_font,
                    bg, "lm")
    site = urlparse(str(brand.get("site_url") or "")).netloc
    hashtags = " ".join(f"#{t}" for t in (brand.get("hashtags") or [])[:2])
    foot_font = _font("bold", 26)
    if site:
        draw.text((x0, SIZE - 66), _fit_line(draw, site, foot_font, width // 2 + 80), font=foot_font, fill=text,
                  anchor="ls")
    if hashtags:
        draw.text((SIZE - margin, SIZE - 66), hashtags, font=foot_font, fill=accent, anchor="rs")
    return image
