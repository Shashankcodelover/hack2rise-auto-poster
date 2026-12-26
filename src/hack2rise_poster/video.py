"""Short vertical videos (1080x1920 MP4, H.264 + AAC) for YouTube Shorts and Instagram Reels.

Two ways a video is made:

* generated (always available): an animated short drawn from the event's checked facts. Pillow draws
  every frame in the card's palette and fonts and pipes it into ffmpeg; the music is synthesised here
  from a seeded chord progression, so nothing is downloaded and no licence is needed;
* the team's own clip (sheet column video_url): fitted to 9:16 on a blurred copy of itself, lightly
  sharpened, loudness-normalised to -14 LUFS (the level YouTube and Instagram play at), branded with
  the deadline and closed with the Hack2Rise end card.

ffmpeg comes from the imageio-ffmpeg wheel (a static build with libx264 and AAC), so a GitHub runner
needs nothing installed. Every problem raises VideoError: the video platforms fail, the others still post.
"""

from __future__ import annotations

import logging
import math
import random
import re
import shutil
import subprocess
import tempfile
import time
import wave
from array import array
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

import requests
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps

from .card import (
    PosterError,
    PosterSet,
    _card_colors,
    _card_text,
    _clock,
    _draw_mixed,
    _fit_line,
    _font,
    _glow,
    _mix,
    _rgb,
    _sunrise,
    _wrap,
    download_image,
)
from .config import Config, redact
from .facts import Facts, build_facts
from .models import Item

log = logging.getLogger("hack2rise_poster")

W, H = 1080, 1920
FPS = 30
MARGIN = 84
CONTENT_W = W - 2 * MARGIN
HEADER_Y = 132
# Shorts and Reels draw the title, caption and buttons over the bottom ~400 px and the right edge:
# nothing important is placed below SAFE_BOTTOM.
SAFE_BOTTOM = 1500
END_CARD_SECONDS = 3.5
CROSSFADE = 0.36
# The hook starts part-way through its animation, so the very first frame (the one shown in feeds before
# the video plays) already carries the badge and the title.
HOOK_LEAD = 0.9
MUSIC_RATE = 44100
MIN_CLIP_SECONDS = 3.0

VIDEO_CODEC = (
    "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
    "-profile:v", "high", "-level", "4.1", "-g", str(FPS * 2), "-maxrate", "10M", "-bufsize", "20M",
)
# 48 kHz stereo AAC: within Instagram's Reels limits (48 kHz max) and YouTube's recommendation.
AUDIO_CODEC = ("-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2")


class VideoError(Exception):
    """The video could not be made: the video platforms fail, every other platform still posts."""


@dataclass
class VideoSet:
    path: Path
    seconds: float
    source: str  # "generated" or "clip"
    cover_ms: int  # a moment where the title and the countdown are on screen (Reels cover frame)
    size_bytes: int


# ---------------------------------------------------------------- ffmpeg


def ffmpeg_exe() -> str:
    """The bundled static ffmpeg (same build everywhere), else one on PATH."""
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:  # not installed, or no binary for this machine
        found = shutil.which("ffmpeg")
        if found:
            return found
        raise VideoError("ffmpeg not found: run `pip install imageio-ffmpeg` (it is in the project's dependencies)") \
            from exc


def ffmpeg_version(exe: str | None = None) -> str:
    exe = exe or ffmpeg_exe()
    try:
        out = subprocess.run([exe, "-hide_banner", "-version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise VideoError(f"ffmpeg does not start: {exc}") from exc
    first = (out.stdout or "").splitlines()[:1]
    if out.returncode != 0 or not first:
        raise VideoError(f"ffmpeg does not start (exit {out.returncode})")
    return first[0]


def _tail(path: Path, limit: int = 600) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return redact(" ".join(text.split())[-limit:])


def _run_ffmpeg(cmd: list[str], timeout: float, log_path: Path) -> None:
    with open(log_path, "wb") as err:
        try:
            done = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
                                  timeout=timeout, check=False)
        except subprocess.TimeoutExpired as exc:
            raise VideoError(f"ffmpeg took longer than {int(timeout)} s") from exc
        except OSError as exc:
            raise VideoError(f"ffmpeg does not start: {exc}") from exc
    if done.returncode != 0:
        raise VideoError(f"ffmpeg failed (exit {done.returncode}): {_tail(log_path)}")


# ---------------------------------------------------------------- music


# (semitones above the key, minor?) per bar: I-V-vi-IV and two friends. Bright, unobtrusive, loopable.
PROGRESSIONS = (
    ((0, False), (7, False), (9, True), (5, False)),
    ((9, True), (5, False), (0, False), (7, False)),
    ((0, False), (9, True), (5, False), (7, False)),
)
KEYS = (0, 2, 5, -3)  # C, D, F, A
BPMS = (100, 108, 116)


def _freq(midi: float) -> float:
    return 440.0 * 2 ** ((midi - 69) / 12)


def synth_music(seconds: float, seed: str = "", rate: int = MUSIC_RATE) -> array:
    """A seeded loop: soft chord pad, pulsing bass, plucked arpeggio, kick, clap and hi-hat.

    Made here sample by sample (pure Python, about a second), so every video has music nobody owns.
    Returns signed 16-bit mono samples.
    """
    rng = random.Random(f"hack2rise:{seed}")
    progression, key, bpm = rng.choice(PROGRESSIONS), rng.choice(KEYS), rng.choice(BPMS)
    beat = int(round(60.0 / bpm * rate))
    bar = 4 * beat
    eighth = beat // 2
    two_pi = 2 * math.pi
    sin, exp = math.sin, math.exp
    fade = int(0.06 * rate)

    cycle = [0.0] * (bar * len(progression))
    for b, (root, minor) in enumerate(progression):
        base = 48 + key + root  # around C3
        third = 3 if minor else 4
        pad = [two_pi * _freq(base + s) / rate for s in (0, third, 7, 12)]
        arp = [two_pi * _freq(base + 12 + s) / rate for s in (0, third, 7, 12, 7, third, 12, 19)]
        bass = two_pi * _freq(base - 12) / rate
        offset = b * bar
        for i in range(bar):
            env = min(1.0, i / fade, (bar - i) / fade)
            s = 0.055 * env * (sin(pad[0] * i) + sin(pad[1] * i) + sin(pad[2] * i) + 0.6 * sin(pad[3] * i))
            k = i % beat
            s += 0.14 * sin(bass * i) * exp(-k / (0.30 * rate))
            j, q = divmod(i, eighth)
            s += 0.07 * sin(arp[j % len(arp)] * q) * exp(-q / (0.16 * rate))
            cycle[offset + i] = s

    total = max(1, int(seconds * rate))
    track = [cycle[i % len(cycle)] for i in range(total)]

    kick = [sin(two_pi * (45 * t + (110 / 28) * (1 - exp(-28 * t)))) * exp(-10 * t)
            for t in (n / rate for n in range(int(0.28 * rate)))]
    noise = [rng.uniform(-1.0, 1.0) for _ in range(int(0.14 * rate))]
    hat = [noise[n] * exp(-90 * n / rate) for n in range(int(0.05 * rate))]
    clap = [noise[n] * exp(-26 * n / rate) for n in range(len(noise))]

    def add(buffer: list[float], start: int, gain: float) -> None:
        for n, value in enumerate(buffer[: max(0, total - start)]):
            track[start + n] += gain * value

    for number, start in enumerate(range(0, total, beat)):
        add(kick, start, 0.34)
        add(hat, start + eighth, 0.05)
        if number % 2 == 1:
            add(clap, start, 0.07)

    peak = max(1e-9, max(abs(v) for v in track))
    gain = 0.5 / peak  # about -6 dBFS: background music, the text carries the message
    fade_in, fade_out = int(0.15 * rate), int(min(1.2, seconds / 3) * rate)
    samples = array("h")
    for i, value in enumerate(track):
        env = min(1.0, i / fade_in if fade_in else 1.0, (total - i) / fade_out if fade_out else 1.0)
        samples.append(int(max(-1.0, min(1.0, value * gain * env)) * 32767))
    return samples


def write_wav(path: Path, samples: array, rate: int = MUSIC_RATE) -> Path:
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples.tobytes())
    return path


def music_input(cfg: Config, seconds: float, seed: str, work_dir: Path) -> list[str]:
    """ffmpeg input arguments for the soundtrack: the configured file (looped), synthesised music, or silence."""
    choice = str(cfg.get("video.music", "auto") or "auto").strip()
    if choice.lower() in ("none", "off", "false", "silent"):
        return ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
    if choice.lower() != "auto":
        path = (cfg.root / choice).resolve()
        if path.is_file():
            return ["-stream_loop", "-1", "-i", str(path)]
        log.warning("video.music file %s not found: using the built-in music", choice)
    name = re.sub(r"[^A-Za-z0-9]", "", seed)[:16] or "track"
    wav = write_wav(work_dir / f"music-{name}-{int(seconds * 1000)}.wav", synth_music(seconds + 0.5, seed))
    return ["-i", str(wav)]


# ---------------------------------------------------------------- drawing helpers


def _ease(p: float) -> float:
    p = min(max(p, 0.0), 1.0)
    return 1 - (1 - p) ** 3


def _ease_back(p: float) -> float:
    """Ease out with a small overshoot: for badges that 'pop'."""
    p = min(max(p, 0.0), 1.0)
    c = 1.7
    return 1 + (c + 1) * (p - 1) ** 3 + c * (p - 1) ** 2


def _appear(t: float, start: float, duration: float = 0.45) -> float:
    return _ease((t - start) / duration)


_LUTS: dict[int, list[int]] = {}


def _paste(frame: Image.Image, sprite: Image.Image, xy: tuple[int, int], opacity: float = 1.0) -> None:
    """Paste an RGBA sprite onto the RGB frame at the given opacity."""
    if opacity <= 0.01:
        return
    alpha = sprite.getchannel("A")
    if opacity < 0.99:
        level = int(opacity * 100)
        lut = _LUTS.setdefault(level, [int(a * level / 100) for a in range(256)])
        alpha = alpha.point(lut)
    frame.paste(sprite, (int(xy[0]), int(xy[1])), alpha)


def _scaled(sprite: Image.Image, scale: float) -> Image.Image:
    if abs(scale - 1.0) < 0.004:
        return sprite
    size = (max(1, int(sprite.width * scale)), max(1, int(sprite.height * scale)))
    return sprite.resize(size, Image.Resampling.BILINEAR)


def _layer(width: int, height: int) -> tuple[Image.Image, ImageDraw.ImageDraw]:
    image = Image.new("RGBA", (max(1, width), max(1, height)), (0, 0, 0, 0))
    return image, ImageDraw.Draw(image)


def _measure(text: str, font) -> int:
    probe = ImageDraw.Draw(Image.new("L", (1, 1)))
    return int(probe.textlength(text, font=font))


def _text_sprite(text: str, font, fill, shadow: bool = True) -> Image.Image:
    size = int(getattr(font, "size", 40))
    image, draw = _layer(_measure(text, font) + 12, int(size * 1.3) + 10)
    if shadow:
        _draw_mixed(draw, (4, 6), text, font, (0, 0, 0, 110))
    _draw_mixed(draw, (0, 0), text, font, fill)
    return image


def _pill_sprite(text: str, font, fill, color, icon: bool = False, pad: tuple[int, int] = (34, 18)) -> Image.Image:
    size = int(getattr(font, "size", 40))
    icon_w = int(size * 1.15) if icon else 0
    width = _measure(text, font) + 2 * pad[0] + icon_w
    height = size + 2 * pad[1]
    image, draw = _layer(width + 8, height + 12)
    draw.rounded_rectangle((6, 10, width + 6, height + 10), radius=height // 2, fill=(0, 0, 0, 80))
    draw.rounded_rectangle((0, 0, width, height), radius=height // 2, fill=fill)
    if len(fill) < 4 or fill[3] == 255:  # glossy highlight on solid pills (drawn on its own layer to blend)
        gloss, gloss_draw = _layer(width + 8, height + 12)
        gloss_draw.rounded_rectangle((14, 6, width - 14, height // 2 - 2), radius=height // 4,
                                     fill=(255, 255, 255, 46))
        image.alpha_composite(gloss)
    if icon:
        _clock(draw, pad[0] + size // 2, height // 2, int(size * 0.42), color)
    draw.text((pad[0] + icon_w, height // 2), text, font=font, fill=color, anchor="lm")
    return image


def _fit_font(role: str, text: str, width: int, start: int, smallest: int):
    size = start
    while size > smallest and _measure(text, _font(role, size)) > width:
        size -= 2
    return _font(role, size)


def _title_lines(title: str, width: int, max_height: int, start: int, smallest: int, max_lines: int = 4):
    probe = ImageDraw.Draw(Image.new("L", (1, 1)))
    size = start
    font, lines = _font("heavy", size), [title]
    while size >= smallest:
        font = _font("heavy", size)
        lines = _wrap(probe, title, font, width)
        longest = max((probe.textlength(word, font=font) for word in title.split()), default=0)
        if longest <= width and len(lines) <= max_lines and len(lines) * int(size * 1.08) <= max_height:
            break
        size -= 4
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = _fit_line(probe, lines[-1] + " …", font, width)
    return font, lines, int(getattr(font, "size", start) * 1.08)


def _vertical_gradient(width: int, height: int, top, bottom) -> Image.Image:
    small = Image.new("RGB", (16, 64))
    small.putdata([_mix(top, bottom, (y / 63) * 0.85 + (x / 15) * 0.15) for y in range(64) for x in range(16)])
    return small.resize((width, height), Image.Resampling.BICUBIC)


def _days_left(item: Item, now: datetime, cfg: Config) -> int | None:
    if item.deadline is None:
        return None
    tz = cfg.tz()
    days = (item.deadline.astimezone(tz).date() - now.astimezone(tz).date()).days
    return days if 0 <= days <= 99 else None


# ---------------------------------------------------------------- the generated short


class ShortRenderer:
    """Draws frame t of the generated short. Heavy parts (text, tiles, poster) are drawn once as sprites;
    each frame only crops the drifting background and pastes sprites at eased positions."""

    def __init__(
        self,
        item: Item,
        cfg: Config,
        now: datetime,
        seconds: float,
        poster: Image.Image | None = None,
        end_card_only: bool = False,
    ):
        self.item, self.cfg, self.now = item, cfg, now
        self.seconds = float(seconds)
        self.facts: Facts = build_facts(item, now, cfg.tz())
        pal = {k: _rgb(v) for k, v in _card_colors(cfg).items()}
        self.bg, self.bg2, self.accent, self.pop, self.text = (pal["bg"], pal["bg2"], pal["accent"], pal["pop"],
                                                               pal["text"])
        self.soft = _mix(self.text, self.bg, 0.28)
        self.is_event = bool(self.facts.deadline or self.facts.when)
        self.days = _days_left(item, now, cfg)
        self._background()
        self._header()
        self._count_cache: dict[int, Image.Image] = {}
        self.timeline = self._plan(poster is not None, end_card_only)
        names = {name for name, _, _ in self.timeline}
        if "hook" in names:
            self._hook()
        if "facts" in names:
            self._facts()
        if "about" in names:
            self._about()
        if "poster" in names and poster is not None:
            self._poster(poster)
        self._cta()

    # ------------------------------------------------------------ plan

    def _plan(self, has_poster: bool, end_card_only: bool) -> list[tuple[str, float, float]]:
        total = self.seconds
        if end_card_only:
            return [("cta", 0.0, total)]
        hook, cta = 3.2, 3.4
        rest = max(3.0, total - hook - cta)
        extras: list[str] = []
        if has_poster:
            extras.append("poster")
        summary = _card_text(self.item.summary)
        f = self.facts
        has_tiles = any((f.deadline, f.prize, f.where, f.team, f.when, f.organizer))
        if len(summary) >= 40 and has_tiles:  # without tiles the facts scene already shows the summary
            extras.append("about")
        extra_len = 2.8
        while extras and rest - extra_len * len(extras) < 4.4:
            extras.pop()  # "about" goes first, then the poster: the facts always get time
        facts_len = rest - extra_len * len(extras)
        plan = [("hook", 0.0, hook), ("facts", hook, hook + facts_len)]
        at = hook + facts_len
        for name in extras:
            plan.append((name, at, at + extra_len))
            at += extra_len
        plan.append(("cta", at, total))
        return plan

    @property
    def cover_ms(self) -> int:
        for name, start, _ in self.timeline:
            if name == "hook":
                return int((start + 1.8) * 1000)
        return 1000

    # ------------------------------------------------------------ static layers

    def _background(self) -> None:
        drift = 220
        base = _vertical_gradient(W, H + drift, self.bg, self.bg2).convert("RGBA")
        _glow(base, (W - 140, 260), 420, self.accent, 150)
        _glow(base, (90, H - 380), 400, self.pop, 120)
        _glow(base, (W // 2, H // 2 + 200), 360, self.bg2, 110)
        image = base.convert("RGB")
        dots = ImageDraw.Draw(image, "RGBA")
        for gx in range(36, W, 48):
            for gy in range(36, H + drift, 48):
                dots.ellipse((gx - 1, gy - 1, gx + 1, gy + 1), fill=self.text + (24,))
        self.background = image
        self.drift = drift

    def _header(self) -> None:
        name = _card_text(str(self.cfg.brand.get("name") or "Hack2Rise"))
        font = _font("heavy", 46)
        image, draw = _layer(_measure(name, font) + 90, 70)
        _sunrise(draw, 0, 6, 50, self.accent)
        draw.text((70, 54), name, font=font, fill=self.text, anchor="ls")
        self.header = image

    def _hook(self) -> None:
        facts = self.facts
        badge_font = _font("heavy", 40)
        if self.days == 0:
            badge, color = "LAST DAY TO REGISTER", self.pop
        elif self.days is not None and facts.urgent:
            badge, color = f"CLOSES IN {self.days} DAY{'S' if self.days != 1 else ''}", self.pop
        elif facts.deadline_short:
            badge, color = facts.deadline_short.upper(), self.accent
        else:
            top_n = int(self.cfg.get("source.top_n", 3))
            badge = f"TODAY'S #{self.item.rank} PICK" if self.item.rank <= top_n else "BONUS PICK"
            color = self.accent
        badge = _fit_line(ImageDraw.Draw(Image.new("L", (1, 1))), badge, badge_font, CONTENT_W - 140)
        self.badge = _pill_sprite(badge, badge_font, color + (255,), self.bg, icon=bool(facts.deadline_short))

        title = _card_text(self.item.title) or "Hack2Rise pick"
        has_counter = self.days is not None or bool(facts.prize)
        room = 560 if has_counter else 860
        font, lines, line_h = _title_lines(title, CONTENT_W, room, 128, 64)
        self.title_sprites = [_text_sprite(line, font, self.text) for line in lines]
        self.title_line_h = line_h
        organizer = _card_text(facts.organizer or self.item.organizer)
        self.organizer = None
        if organizer:
            by_font = _font("sans_bold", 40)
            line = _fit_line(ImageDraw.Draw(Image.new("L", (1, 1))), f"by {organizer}", by_font, CONTENT_W)
            self.organizer = _text_sprite(line, by_font, self.soft, shadow=False)

        self.counter_label = None
        self.prize_big = None
        if self.days is not None:
            label = "LAST DAY" if self.days == 0 else ("DAY LEFT TO REGISTER" if self.days == 1
                                                      else "DAYS LEFT TO REGISTER")
            self.counter_label = _text_sprite(label, _font("heavy", 46), self.text)
        elif facts.prize:
            prize_font = _fit_font("heavy", _card_text(facts.prize), CONTENT_W, 110, 56)
            self.prize_big = (_text_sprite("PRIZE", _font("heavy", 44), self.accent, shadow=False),
                              _text_sprite(_card_text(facts.prize), prize_font, self.text))

    def _count_sprite(self, value: int) -> Image.Image:
        if value not in self._count_cache:
            text = "TODAY" if value == 0 else str(value)
            font = _font("heavy", 210 if value == 0 else 320)
            self._count_cache[value] = _text_sprite(text, font, self.pop if self.facts.urgent else self.accent)
        return self._count_cache[value]

    def _digits_bottom(self, value: int) -> int:
        """Where the drawn digits end inside their sprite (the sprite also has room for descenders)."""
        text = "TODAY" if value == 0 else str(value)
        font = _font("heavy", 210 if value == 0 else 320)
        return int(font.getbbox(text, anchor="la")[3])

    def _tile(self, label: str, value: str) -> Image.Image:
        tile_h = 144
        image, draw = _layer(CONTENT_W, tile_h)
        draw.rounded_rectangle((0, 0, CONTENT_W - 1, tile_h - 1), radius=28, fill=self.text + (34,),
                               outline=self.text + (70,), width=2)
        draw.rounded_rectangle((28, 30, 38, 62), radius=5, fill=self.accent + (255,))
        draw.text((54, 46), label, font=_font("bold", 30), fill=self.accent, anchor="lm")
        value = _card_text(value)
        font = _fit_font("bold", value, CONTENT_W - 64, 54, 38)
        value = _fit_line(draw, value, font, CONTENT_W - 64)
        _draw_mixed(draw, (30, 102), value, font, self.text, "lm")
        return image

    def _facts(self) -> None:
        facts = self.facts
        small_title = _card_text(self.item.title) or "Hack2Rise pick"
        font = _font("bold", 54)
        probe = ImageDraw.Draw(Image.new("L", (1, 1)))
        lines = _wrap(probe, small_title, font, CONTENT_W)
        if len(lines) > 2:
            lines = lines[:2]
            lines[-1] = _fit_line(probe, lines[-1] + " …", font, CONTENT_W)
        self.small_title = [_text_sprite(line, font, self.text) for line in lines]
        rows = [
            ("REGISTRATION CLOSES", facts.deadline and facts.deadline.split(" (")[0]),
            ("PRIZE", facts.prize),
            ("WHERE", facts.where),
            ("TEAM", facts.team),
            ("EVENT DATES", facts.when),
            ("ORGANISED BY", facts.organizer),
        ]
        self.tiles = [self._tile(label, value) for label, value in rows if value][:5]
        self.facts_text: list[Image.Image] = []
        if not self.tiles:  # news, tools, credits: show the summary instead
            body = _font("sans", 54)
            for line in _wrap(probe, _card_text(self.item.summary), body, CONTENT_W)[:10]:
                self.facts_text.append(_text_sprite(line, body, self.text, shadow=False))

    def _about(self) -> None:
        self.about_label = _pill_sprite("ABOUT", _font("heavy", 34), self.text + (40,), self.text)
        body = _font("sans", 54)
        probe = ImageDraw.Draw(Image.new("L", (1, 1)))
        lines = _wrap(probe, _card_text(self.item.summary), body, CONTENT_W)
        if len(lines) > 10:
            lines = lines[:10]
            lines[-1] = _fit_line(probe, lines[-1] + " …", body, CONTENT_W)
        self.about_lines = [_text_sprite(line, body, self.text, shadow=False) for line in lines]

    def _poster(self, poster: Image.Image) -> None:
        backdrop = ImageOps.fit(poster.convert("RGB"), (W, H), Image.Resampling.LANCZOS)
        backdrop = ImageEnhance.Brightness(backdrop.filter(ImageFilter.GaussianBlur(36))).enhance(0.42)
        self.poster_backdrop = Image.blend(backdrop, Image.new("RGB", (W, H), self.bg), 0.35)
        front = ImageOps.contain(poster.convert("RGB"), (CONTENT_W, 1080), Image.Resampling.LANCZOS)
        frame, draw = _layer(front.width + 28, front.height + 36)
        draw.rounded_rectangle((8, 16, front.width + 20, front.height + 30), radius=30, fill=(0, 0, 0, 110))
        draw.rounded_rectangle((0, 0, front.width + 12, front.height + 12), radius=30, fill=self.text + (255,))
        mask = Image.new("L", front.size, 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, front.width - 1, front.height - 1), radius=24, fill=255)
        frame.paste(front, (6, 6), mask)
        self.poster_front = frame
        self.poster_label = _pill_sprite("OFFICIAL POSTER", _font("heavy", 34), self.text + (40,), self.text)

    def _cta(self) -> None:
        brand = self.cfg.brand
        headline = "REGISTER NOW" if self.is_event else "READ MORE"
        self.cta_head = _text_sprite(headline, _fit_font("heavy", headline, CONTENT_W, 132, 80), self.text)
        site = urlparse(str(brand.get("site_url") or "")).netloc or _card_text(str(brand.get("name") or ""))
        site_font = _fit_font("heavy", site, CONTENT_W - 200, 70, 40)
        bar_h = 132
        bar_w = min(CONTENT_W, _measure(site, site_font) + 210)
        image, draw = _layer(bar_w + 10, bar_h + 14)
        draw.rounded_rectangle((6, 12, bar_w + 6, bar_h + 12), radius=40, fill=(0, 0, 0, 90))
        draw.rounded_rectangle((0, 0, bar_w, bar_h), radius=40, fill=self.text + (255,))
        d = bar_h - 28
        draw.ellipse((bar_w - d - 14, 14, bar_w - 14, 14 + d), fill=self.accent + (255,))
        ax, ay = bar_w - 14 - d // 2, bar_h // 2
        for line in ((ax - 22, ay, ax + 18, ay), (ax + 2, ay - 17, ax + 19, ay), (ax + 2, ay + 17, ax + 19, ay)):
            draw.line(line, fill=self.text + (255,), width=9)
        draw.text((44, bar_h // 2), site, font=site_font, fill=self.bg, anchor="lm")
        self.cta_site = image
        self.cta_deadline = None
        if self.facts.deadline_short:
            color = self.pop if self.facts.urgent else self.accent
            self.cta_deadline = _text_sprite(self.facts.deadline_short, _font("heavy", 56), color)
        tagline = _card_text(str((brand.get("cta") if self.is_event else "") or brand.get("tagline") or ""))
        body = _font("sans_bold", 42)
        probe = ImageDraw.Draw(Image.new("L", (1, 1)))
        self.cta_lines = [_text_sprite(line, body, self.soft, shadow=False)
                          for line in _wrap(probe, tagline, body, CONTENT_W)[:3]]
        follow = "Follow for more hackathon picks" if self.is_event else "Follow for more picks"
        self.cta_follow = _pill_sprite(follow, _font("bold", 38), self.text + (36,), self.text)

    # ------------------------------------------------------------ scenes

    def _draw_hook(self, frame: Image.Image, u: float) -> None:
        y = 262
        if self.counter_label is None and self.prize_big is None:  # title alone: centre it in the safe area
            block = self.badge.height + 46 + self.title_line_h * len(self.title_sprites)
            block += (self.organizer.height + 14) if self.organizer is not None else 0
            y = max(y, (262 + SAFE_BOTTOM - 120 - block) // 2)
        p = _ease_back((u - 0.05) / 0.5)
        if p > 0:
            badge = _scaled(self.badge, 0.6 + 0.4 * p)
            _paste(frame, badge, (MARGIN, y + (self.badge.height - badge.height) // 2), min(1.0, p * 1.6))
        y += self.badge.height + 46
        for n, sprite in enumerate(self.title_sprites):
            a = _appear(u, 0.30 + 0.12 * n, 0.5)
            _paste(frame, sprite, (MARGIN, y + (1 - a) * 70), a)
            y += self.title_line_h
        if self.organizer is not None:
            a = _appear(u, 0.45 + 0.12 * len(self.title_sprites), 0.5)
            _paste(frame, self.organizer, (MARGIN, y + 14 + (1 - a) * 40), a)
            y += self.organizer.height + 14
        top = max(y + 60, 1000)
        if self.counter_label is not None and self.days is not None:
            # Always the true number (any frame can become a thumbnail): it pops in, it never counts.
            p = _ease_back((u - 0.45) / 0.5)
            if p > 0:
                number = self._count_sprite(self.days)
                scaled = _scaled(number, 0.75 + 0.25 * p)
                base_y = min(top, SAFE_BOTTOM - 400)
                _paste(frame, scaled, (MARGIN - 8, base_y + (number.height - scaled.height) // 2), min(1.0, p * 1.5))
                _paste(frame, self.counter_label, (MARGIN, base_y + self._digits_bottom(self.days) + 26),
                       _appear(u, 0.7, 0.4))
        elif self.prize_big is not None:
            a = _appear(u, 0.75, 0.5)
            label, value = self.prize_big
            base_y = min(top, SAFE_BOTTOM - 260)
            _paste(frame, label, (MARGIN, base_y + (1 - a) * 50), a)
            _paste(frame, value, (MARGIN, base_y + 70 + (1 - a) * 50), a)

    def _draw_facts(self, frame: Image.Image, u: float) -> None:
        y = 262
        a = _appear(u, 0.0, 0.3)
        for sprite in self.small_title:
            _paste(frame, sprite, (MARGIN, y), a)
            y += 66
        y += 40
        gap = 22
        for n, tile in enumerate(self.tiles):
            b = _appear(u, 0.25 + 0.28 * n, 0.5)
            _paste(frame, tile, (MARGIN + (1 - b) * 160, y), b)
            y += tile.height + gap
        if self.facts_text:
            y = max(y, (y + SAFE_BOTTOM - 100 - 76 * len(self.facts_text)) // 2)
        for n, line in enumerate(self.facts_text):
            b = _appear(u, 0.25 + 0.08 * n, 0.4)
            _paste(frame, line, (MARGIN, y + (1 - b) * 30), b)
            y += 76

    def _draw_about(self, frame: Image.Image, u: float) -> None:
        block = self.about_label.height + 40 + 76 * len(self.about_lines)
        y = max(262, (262 + SAFE_BOTTOM - 100 - block) // 2)
        _paste(frame, self.about_label, (MARGIN, y), _appear(u, 0.0, 0.3))
        y += self.about_label.height + 40
        for n, line in enumerate(self.about_lines):
            b = _appear(u, 0.15 + 0.07 * n, 0.4)
            _paste(frame, line, (MARGIN, y + (1 - b) * 30), b)
            y += 76

    def _draw_poster(self, frame: Image.Image, u: float, length: float) -> None:
        frame.paste(self.poster_backdrop, (0, 0))
        scale = 0.92 + 0.08 * _ease(u / max(length, 0.1))
        front = _scaled(self.poster_front, scale)
        top = 262 + self.poster_label.height + 30
        room = SAFE_BOTTOM - top
        y = top + max(0, (room - front.height) // 2)
        _paste(frame, front, ((W - front.width) // 2, y), _appear(u, 0.0, 0.35))
        _paste(frame, self.poster_label, (MARGIN, 262), _appear(u, 0.1, 0.3))

    def _draw_cta(self, frame: Image.Image, u: float) -> None:
        block = self.cta_head.height + 50 + self.cta_site.height + 54 + 58 * len(self.cta_lines) + 50
        block += (self.cta_deadline.height + 26) if self.cta_deadline is not None else 0
        block += self.cta_follow.height
        y = max(300, (262 + SAFE_BOTTOM - block) // 2)
        p = _ease_back((u - 0.05) / 0.55)
        if p > 0:
            head = _scaled(self.cta_head, 0.7 + 0.3 * p)
            _paste(frame, head, ((W - head.width) // 2, y + (self.cta_head.height - head.height) // 2),
                   min(1.0, p * 1.5))
        y += self.cta_head.height + 50
        a = _appear(u, 0.35, 0.45)
        if a > 0:
            pulse = 1.0 + 0.03 * math.sin(max(0.0, u - 0.8) * 2 * math.pi * 1.2) if u > 0.8 else 1.0
            site = _scaled(self.cta_site, pulse)
            _paste(frame, site, ((W - site.width) // 2, y + (self.cta_site.height - site.height) // 2
                                 + (1 - a) * 60), a)
        y += self.cta_site.height + 54
        if self.cta_deadline is not None:
            b = _appear(u, 0.6, 0.4)
            _paste(frame, self.cta_deadline, ((W - self.cta_deadline.width) // 2, y + (1 - b) * 30), b)
            y += self.cta_deadline.height + 26
        for n, line in enumerate(self.cta_lines):
            b = _appear(u, 0.75 + 0.08 * n, 0.4)
            _paste(frame, line, ((W - line.width) // 2, y + (1 - b) * 24), b)
            y += 58
        b = _appear(u, 1.1, 0.4)
        _paste(frame, self.cta_follow, ((W - self.cta_follow.width) // 2, y + 50 + (1 - b) * 30), b)

    def _scene(self, index: int, t: float) -> Image.Image:
        name, start, end = self.timeline[index]
        offset = int(self.drift * min(max(t / max(self.seconds, 0.1), 0.0), 1.0))
        frame = self.background.crop((0, offset, W, offset + H))
        u = t - start
        if name == "hook":
            self._draw_hook(frame, u + HOOK_LEAD)
        elif name == "facts":
            self._draw_facts(frame, u)
        elif name == "about":
            self._draw_about(frame, u)
        elif name == "poster":
            self._draw_poster(frame, u, end - start)
        else:
            self._draw_cta(frame, u)
        return frame

    def frame(self, t: float) -> Image.Image:
        index = 0
        for n, (_, start, end) in enumerate(self.timeline):
            if start <= t < end or n == len(self.timeline) - 1:
                index = n
                break
        frame = self._scene(index, t)
        _, start, end = self.timeline[index]
        half = CROSSFADE / 2
        if index + 1 < len(self.timeline) and t > end - half:
            frame = Image.blend(frame, self._scene(index + 1, t), (t - (end - half)) / CROSSFADE)
        elif index > 0 and t < start + half:
            frame = Image.blend(self._scene(index - 1, t), frame, 0.5 + (t - start) / CROSSFADE)
        _paste(frame, self.header, (MARGIN, HEADER_Y))
        draw = ImageDraw.Draw(frame)
        draw.rectangle((0, 0, int(W * min(1.0, t / max(self.seconds, 0.1))), 9), fill=self.accent)
        return frame


def _encode(
    renderer: ShortRenderer,
    out: Path,
    audio_args: list[str],
    timeout: float,
    work_dir: Path,
    fps: int = FPS,
    progress: Callable[[int, int], None] | None = None,
) -> None:
    exe = ffmpeg_exe()
    seconds = renderer.seconds
    frames = max(1, int(round(seconds * fps)))
    cmd = [
        exe, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(fps), "-i", "pipe:0",
        *audio_args,
        "-map", "0:v:0", "-map", "1:a:0", "-t", f"{seconds:.3f}",
        *VIDEO_CODEC, "-r", str(fps), *AUDIO_CODEC, "-movflags", "+faststart", str(out),
    ]
    log_path = work_dir / f"{out.stem}-ffmpeg.log"
    deadline = time.monotonic() + timeout
    with open(log_path, "wb") as err:
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err)
        except OSError as exc:
            raise VideoError(f"ffmpeg does not start: {exc}") from exc
        try:
            assert proc.stdin is not None
            for n in range(frames):
                if time.monotonic() > deadline:
                    raise VideoError(f"the video took longer than {int(timeout)} s to make")
                proc.stdin.write(renderer.frame(n / fps).tobytes())
                if progress is not None:
                    progress(n + 1, frames)
            proc.stdin.close()
            proc.wait(timeout=max(10.0, deadline - time.monotonic()))
        except BrokenPipeError:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            raise VideoError(f"ffmpeg took longer than {int(timeout)} s") from exc
        except BaseException:
            proc.kill()
            proc.wait(timeout=30)
            raise
    if proc.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
        raise VideoError(f"ffmpeg failed (exit {proc.returncode}): {_tail(log_path)}")


# ---------------------------------------------------------------- the team's own clip


@dataclass
class ClipInfo:
    duration: float
    width: int
    height: int
    has_audio: bool


_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")
_VIDEO_RE = re.compile(r"Stream #\d+:\d+.*?: Video: [^\n]*?(\d{2,5})x(\d{2,5})")
_AUDIO_RE = re.compile(r"Stream #\d+:\d+.*?: Audio: ")


def probe(path: Path, exe: str | None = None) -> ClipInfo:
    """Duration, size and audio presence, read from ffmpeg's own report (the bundled build has no ffprobe)."""
    exe = exe or ffmpeg_exe()
    try:
        out = subprocess.run([exe, "-hide_banner", "-i", str(path)], capture_output=True, text=True, timeout=60,
                             check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise VideoError(f"ffmpeg could not read the clip: {exc}") from exc
    report = out.stderr or ""
    video = _VIDEO_RE.search(report)
    duration = _DURATION_RE.search(report)
    if not video or not duration:
        raise VideoError("the video link is not a video file ffmpeg can read (use an MP4 or MOV file link)")
    hours, minutes, secs = duration.groups()
    width, height = int(video.group(1)), int(video.group(2))
    if re.search(r"rotation of -?90", report) or re.search(r"rotate\s*:\s*-?(90|270)", report):
        width, height = height, width  # phone clips: shown upright after ffmpeg's auto-rotation
    return ClipInfo(int(hours) * 3600 + int(minutes) * 60 + float(secs), width, height,
                    bool(_AUDIO_RE.search(report)))


def download_clip(url: str, session: requests.Session, dest: Path, max_bytes: int, timeout: float) -> Path:
    if not re.match(r"^https?://", url or ""):
        raise VideoError("video_url must be an http(s) link")
    try:
        resp = session.get(url, timeout=timeout, stream=True)
    except requests.RequestException as exc:
        raise VideoError(redact(f"video download failed: {exc}")) from exc
    try:
        if resp.status_code != 200:
            raise VideoError(f"video download failed: HTTP {resp.status_code}")
        ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype.startswith("text/"):
            raise VideoError(
                "the video link opens a web page, not a video file: use a direct download link (a Google Drive "
                "file must be shared as 'Anyone with the link'; Drive asks to confirm files over 100 MB, so keep "
                "clips smaller)"
            )
        written = 0
        with open(dest, "wb") as handle:
            for chunk in resp.iter_content(chunk_size=1 << 20):
                written += len(chunk)
                if written > max_bytes:
                    raise VideoError(f"the video is larger than {max_bytes // (1024 * 1024)} MB")
                handle.write(chunk)
    except VideoError:
        raise
    except Exception as exc:
        raise VideoError(redact(f"video download failed: {exc!r}")) from exc
    finally:
        resp.close()
    if written == 0:
        raise VideoError("video download was empty")
    return dest


def _clip_overlay(renderer: ShortRenderer, path: Path) -> Path:
    """Transparent 1080x1920 layer for the team's clip: brand chip, deadline and title at the top."""
    image, draw = _layer(W, H)
    chip_w = renderer.header.width + 44
    draw.rounded_rectangle((MARGIN - 22, HEADER_Y - 14, MARGIN - 22 + chip_w, HEADER_Y + 82), radius=40,
                           fill=renderer.bg + (190,))
    image.alpha_composite(renderer.header, (MARGIN, HEADER_Y))
    y = HEADER_Y + 110
    if renderer.facts.deadline_short:
        color = renderer.pop if renderer.facts.urgent else renderer.accent
        badge = _pill_sprite(renderer.facts.deadline_short.upper(), _font("heavy", 34), color + (255,), renderer.bg,
                             icon=True)
        image.alpha_composite(badge, (MARGIN - 6, y))
        y += badge.height + 14
    font = _font("heavy", 50)
    lines = _wrap(draw, _card_text(renderer.item.title), font, CONTENT_W - 40)
    if len(lines) > 2:
        lines = lines[:2]
        lines[-1] = _fit_line(draw, lines[-1] + " …", font, CONTENT_W - 40)
    if lines:
        box_h = 40 + 60 * len(lines)
        draw.rounded_rectangle((MARGIN - 22, y, W - MARGIN + 22, y + box_h), radius=30, fill=renderer.bg + (170,))
        ty = y + 20
        for line in lines:
            _draw_mixed(draw, (MARGIN, ty), line, font, renderer.text)
            ty += 60
    image.save(path, "PNG")
    return path


def _improve_clip(
    item: Item, cfg: Config, session: requests.Session, now: datetime, out: Path, work_dir: Path, timeout: float
) -> VideoSet:
    started = time.monotonic()
    exe = ffmpeg_exe()
    src = work_dir / f"{item.id}-clip-source"
    max_mb = float(cfg.get("video.max_download_mb", 200))
    download_clip(str(item.video_url), session, src, int(max_mb * 1024 * 1024), float(cfg.get("video.download_timeout",
                                                                                            120)))
    info = probe(src, exe)
    max_clip = float(cfg.get("video.max_clip_seconds", 55))
    length = min(info.duration, max_clip)
    if length < MIN_CLIP_SECONDS:
        raise VideoError(f"the clip is {info.duration:.1f} s long: at least {MIN_CLIP_SECONDS:.0f} s is needed")
    log.info("clip: %.1f s %dx%d, %s audio; using %.1f s", info.duration, info.width, info.height,
             "with" if info.has_audio else "no", length)

    renderer = ShortRenderer(item, cfg, now, END_CARD_SECONDS, end_card_only=True)
    end_card = work_dir / f"{item.id}-endcard.mp4"
    _encode(renderer, end_card, music_input(cfg, END_CARD_SECONDS, item.id + "end", work_dir),
            max(60.0, timeout - (time.monotonic() - started)), work_dir)

    inputs = ["-t", f"{length:.3f}", "-i", str(src)]
    overlay = bool(cfg.get("video.clip_overlay", True))
    index = 1
    if overlay:
        inputs += ["-i", str(_clip_overlay(renderer, work_dir / f"{item.id}-overlay.png"))]
        overlay_index, index = index, index + 1
    inputs += ["-i", str(end_card)]
    end_index, index = index, index + 1
    if not info.has_audio:
        inputs += music_input(cfg, length, item.id, work_dir)
        music_index = index

    fill = (f"fps={FPS},scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
            "gblur=sigma=40,eq=brightness=-0.15:saturation=1.15,setsar=1")
    fit = (f"fps={FPS},scale={W}:{H}:force_original_aspect_ratio=decrease:flags=lanczos,setsar=1,"
           "unsharp=5:5:0.6:5:5:0,eq=contrast=1.04:saturation=1.08")
    graph = [
        "[0:v]split=2[c1][c2]",
        f"[c1]{fill}[bg]",
        f"[c2]{fit}[fg]",
        "[bg][fg]overlay=(W-w)/2:(H-h)/2:shortest=1[base]",
    ]
    if overlay:
        graph.append(f"[base][{overlay_index}:v]overlay=0:0:eof_action=repeat[branded]")
    else:
        graph.append("[base]null[branded]")
    graph.append(f"[branded]format=yuv420p,setsar=1,trim=duration={length:.3f},setpts=PTS-STARTPTS[v0]")
    stereo = "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo"
    fade = f"afade=t=out:st={max(0.0, length - 0.6):.3f}:d=0.6"
    if info.has_audio:
        graph.append(f"[0:a]aresample=48000,loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000,{stereo},apad,"
                     f"atrim=duration={length:.3f},{fade},asetpts=PTS-STARTPTS[a0]")
    else:
        graph.append(f"[{music_index}:a]aresample=48000,{stereo},apad,atrim=duration={length:.3f},{fade},"
                     "asetpts=PTS-STARTPTS[a0]")
    graph += [
        f"[{end_index}:v]fps={FPS},format=yuv420p,setsar=1[v1]",
        f"[{end_index}:a]aresample=48000,{stereo}[a1]",
        "[v0][a0][v1][a1]concat=n=2:v=1:a=1[v][a]",
    ]
    cmd = [exe, "-y", "-hide_banner", "-loglevel", "error", *inputs, "-filter_complex", ";".join(graph),
           "-map", "[v]", "-map", "[a]", *VIDEO_CODEC, "-r", str(FPS), *AUDIO_CODEC, "-movflags", "+faststart",
           str(out)]
    _run_ffmpeg(cmd, max(60.0, timeout - (time.monotonic() - started)), work_dir / f"{item.id}-clip-ffmpeg.log")
    if not out.is_file() or out.stat().st_size == 0:
        raise VideoError("ffmpeg wrote no video")
    return VideoSet(out, length + END_CARD_SECONDS, "clip", 1000, out.stat().st_size)


# ---------------------------------------------------------------- entry point


def video_seconds(cfg: Config) -> float:
    try:
        seconds = float(cfg.get("video.seconds", 15))
    except (TypeError, ValueError):
        seconds = 15.0
    return min(60.0, max(10.0, seconds))


def make_video(
    item: Item,
    cfg: Config,
    out: Path,
    *,
    poster: PosterSet | Image.Image | None = None,
    session: requests.Session | None = None,
    now: datetime | None = None,
    work_dir: Path | None = None,
    seconds: float | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> VideoSet:
    """Make the short for one item at `out` (an .mp4 path). Raises VideoError on any problem.

    With a sheet video_url (and video.use_clip on) the team's clip is improved; if that clip cannot be used
    the generated short is made instead, so the post still has a video.
    """
    now = now or datetime.now(UTC)
    out.parent.mkdir(parents=True, exist_ok=True)
    timeout = float(cfg.get("video.timeout", 300))
    own_dir = work_dir is None
    work = Path(tempfile.mkdtemp(prefix="hack2rise-video-")) if own_dir else Path(work_dir)  # type: ignore[arg-type]
    started = time.monotonic()
    try:
        if item.video_url and cfg.get("video.use_clip", True):
            try:
                result = _improve_clip(item, cfg, session or requests.Session(), now, out, work, timeout)
                log.info("video ready from the team's clip: %.1f s, %d KB", result.seconds, result.size_bytes // 1024)
                return result
            except VideoError as exc:
                log.warning("the row's video_url could not be used (%s): making the generated short instead", exc)
        image = poster.original if isinstance(poster, PosterSet) else poster
        length = float(seconds) if seconds is not None else video_seconds(cfg)
        renderer = ShortRenderer(item, cfg, now, length, poster=image)
        audio = music_input(cfg, length, item.id, work)
        _encode(renderer, out, audio, max(30.0, timeout - (time.monotonic() - started)), work, progress=progress)
        result = VideoSet(out, length, "generated", renderer.cover_ms, out.stat().st_size)
        log.info("video ready: %.0f s generated short (%s), %d KB in %.0f s", length,
                 " → ".join(name for name, _, _ in renderer.timeline), result.size_bytes // 1024,
                 time.monotonic() - started)
        return result
    except VideoError:
        raise
    except Exception as exc:  # Pillow internals, disk full: still only the video platforms fail
        raise VideoError(redact(f"unexpected error while making the video: {exc!r}")) from exc
    finally:
        if own_dir:
            shutil.rmtree(work, ignore_errors=True)


def poster_for_video(item: Item, cfg: Config, session: requests.Session) -> Image.Image | None:
    """Download the poster just for the video (the preview has no PosterSet). Any problem: no poster scene."""
    if not item.image_url or not cfg.get("poster.enabled", True):
        return None
    try:
        max_mb = float(cfg.get("poster.max_download_mb", 15))
        return download_image(item.image_url, session, int(max_mb * 1024 * 1024), float(cfg.get("poster.timeout", 20)))
    except PosterError as exc:
        log.info("poster not used in the video: %s", exc)
    except Exception as exc:
        log.info("poster not used in the video (unexpected %s)", redact(repr(exc)))
    return None
