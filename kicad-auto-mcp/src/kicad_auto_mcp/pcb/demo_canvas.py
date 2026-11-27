"""Frame canvas for demo videos: layout, palette, fonts, easing, chrome and title cards.

Every frame of a demo video is an RGBA Pillow image at the render's resolution: 1920x1080 for
test renders, 3840x2160 (4K) for the release render.  The layout is designed on a 1920x1080
grid and scaled by ``U``: every pixel size in the demo modules is written in design units and
passed through ``u()`` (``text_layer`` takes design sizes too), so the whole video changes
resolution by ``set_resolution`` alone, called once before anything is drawn.  Other modules
read the frame sizes through this module (``cv.CW``), never as copies taken at import.  Content shots draw into the card (``CX, CY, CW,
CH``); the chrome (section pill, caption, step counter, progress bar) is drawn over it here, so
captions animate per frame instead of cross-fading two baked headers into each other.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

RESOLUTIONS = {"1080p": 1, "4k": 2}      # output pixels per design pixel (1920x1080 grid)
U = 1
W: int
H: int
SAFE_X: int
SAFE_Y: int
CX: int
CY: int
CW: int
CH: int
RADIUS: int


def u(value: float) -> int:
    """A design-grid length in output pixels."""
    return round(value * U)


def set_resolution(name: str) -> None:
    """Draw every following frame at ``name`` (a key of ``RESOLUTIONS``)."""
    global U, W, H, SAFE_X, SAFE_Y, CX, CY, CW, CH, RADIUS
    U = RESOLUTIONS[name]
    W, H = u(1920), u(1080)
    # Everything sits inside the title-safe area (the middle 90% of the frame, SMPTE ST 2046-1 /
    # EBU R 95), so a player, preview or platform that crops the edges loses nothing.
    SAFE_X, SAFE_Y = u(96), u(54)
    CX, CY, CW, CH = SAFE_X, u(190), u(1728), u(810)
    RADIUS = u(18)
    _header_layers.cache_clear()             # drawn at the previous size
    rounded_mask.cache_clear()


FPS = 30
BG = (12, 15, 20)
CARD = (17, 21, 27)
INK = (242, 244, 247)
MUTED = (140, 150, 162)
FAINT = (52, 60, 70)
ACCENT = (76, 194, 255)
AMBER = (255, 196, 84)
_FONTS = Path("/System/Library/Fonts")


@lru_cache(maxsize=64)
def font(size: int, weight: str = "regular") -> ImageFont.FreeTypeFont:
    """Helvetica (regular, bold, light) or Menlo (mono) at ``size`` output pixels."""
    if weight == "mono":
        return ImageFont.truetype(str(_FONTS / "Menlo.ttc"), size)
    index = {"regular": 0, "bold": 1, "light": 4}[weight]
    return ImageFont.truetype(str(_FONTS / "Helvetica.ttc"), size, index=index)


# ------------------------------------------------------------------ timing

def clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return min(high, max(low, value))


def span(t: float, start: float, end: float) -> float:
    """Progress of ``t`` through ``[start, end]``, clamped to 0..1."""
    return clamp((t - start) / (end - start)) if end > start else float(t >= start)


def smooth(t: float) -> float:
    """Ease in and out (smootherstep)."""
    t = clamp(t)
    return t * t * t * (t * (t * 6 - 15) + 10)


def ease_out(t: float) -> float:
    return 1 - (1 - clamp(t)) ** 3


def back_out(t: float) -> float:
    """Ease out with a small overshoot, for things that pop in."""
    t = clamp(t)
    c = 1.70158
    return 1 + (c + 1) * (t - 1) ** 3 + c * (t - 1) ** 2


PACE_MIN, PACE_MAX, PACE_SLOPE = 1.25, 2.4, 1.3


def pace(amount: float, mid: float) -> float:
    """How much slower than the base timing a step plays, from how much it changed.

    A logistic on the log of ``amount``: a trivial change plays at ``PACE_MIN``, ``mid`` lands
    halfway, and however large a change is it never plays slower than ``PACE_MAX``, so a huge
    step cannot stretch the video without bound.
    """
    if amount <= 0:
        return PACE_MIN
    return PACE_MIN + (PACE_MAX - PACE_MIN) / (1 + (mid / amount) ** PACE_SLOPE)


def reading_time(caption: str) -> float:
    """How long a caption stays up after its step's animation has played."""
    return max(2.4, 0.05 * len(caption))


# ------------------------------------------------------------------ camera

Cam = tuple[float, float, float]          # centre x, centre y, width (source units)


def glide(t: float) -> float:
    """Camera easing: a smooth start and a longer damped arrival that settles without overshoot
    (the Beta(2, 3) distribution: speed ``12 t (1-t)^2`` peaks a third of the way and reaches
    zero with zero acceleration, so the shot eases onto its target and locks there)."""
    t = clamp(t)
    return 1 - (1 - t) ** 3 * (1 + 3 * t)


ZOOM_OUT_HOP = 0.75     # a hop longer than this many view widths pulls back on the way
RHO = math.sqrt(2)      # van Wijk & Nuij's zoom/pan trade-off (the value their study found best)


def fly(a: Cam, b: Cam, e: float) -> Cam:
    """Camera ``e`` (already eased) of the way from ``a`` to ``b``.

    A short hop is the similarity between the two views, played on a log scale: the one point
    that sits at the same place on screen in both views stays put the whole way, so the shot
    zooms into its target instead of sliding sideways while it scales.  A long hop, whose target
    the first view cannot show, follows van Wijk & Nuij's optimal zoom-and-pan path: it pulls
    back just far enough to keep both ends in sight, at a steady perceived speed.  Neither
    path adds a zoom of its own between two views of the same size and nearby centres.
    """
    if e <= 0:
        return a
    if e >= 1:
        return b
    (ax, ay, aw), (bx, by, bw) = a, b
    dx, dy = bx - ax, by - ay
    d = math.hypot(dx, dy)
    if d > ZOOM_OUT_HOP * max(aw, bw):
        b0 = (bw * bw - aw * aw + RHO ** 4 * d * d) / (2 * aw * RHO ** 2 * d)
        b1 = (bw * bw - aw * aw - RHO ** 4 * d * d) / (2 * bw * RHO ** 2 * d)
        r0 = math.log(math.sqrt(b0 * b0 + 1) - b0)
        r1 = math.log(math.sqrt(b1 * b1 + 1) - b1)
        s = e * (r1 - r0) / RHO
        ch = math.cosh(r0)
        k = aw / (RHO ** 2 * d) * (ch * math.tanh(RHO * s + r0) - math.sinh(r0))
        return ax + k * dx, ay + k * dy, aw * ch / math.cosh(RHO * s + r0)
    zoom = math.log(bw / aw)
    width = aw * math.exp(zoom * e)
    k = e if abs(zoom) < 1e-6 else (aw - width) / (aw - bw)
    return ax + k * dx, ay + k * dy, width


def fit(box: tuple[float, float, float, float], aspect: float, pad: float = 0.0,
        min_w: float = 0.0) -> Cam:
    """Camera framing ``box`` (x0, y0, x1, y1) at ``aspect`` with ``pad`` around it."""
    x0, y0, x1, y1 = box
    w, h = max(x1 - x0 + 2 * pad, min_w), y1 - y0 + 2 * pad
    return (x0 + x1) / 2, (y0 + y1) / 2, max(w, h * aspect)


# ------------------------------------------------------------------ drawing helpers

def canvas(color: tuple[int, int, int] = BG) -> Image.Image:
    return Image.new("RGBA", (W, H), (*color, 255))


@lru_cache(maxsize=4)
def rounded_mask(width: int, height: int, radius: int | None = None) -> Image.Image:
    radius = RADIUS if radius is None else radius
    scale = 4
    big = Image.new("L", (width * scale, height * scale), 0)
    ImageDraw.Draw(big).rounded_rectangle((0, 0, width * scale - 1, height * scale - 1),
                                          radius * scale, fill=255)
    return big.resize((width, height), Image.LANCZOS)


def place_card(frame: Image.Image, content: Image.Image) -> Image.Image:
    """Paste a ``CW x CH`` content image into the card with rounded corners."""
    frame.paste(content.convert("RGBA"), (CX, CY), rounded_mask(CW, CH))
    return frame


def with_alpha(image: Image.Image, alpha: float) -> Image.Image:
    if alpha >= 1:
        return image
    out = image.copy()
    out.putalpha(out.getchannel("A").point(lambda v: int(v * clamp(alpha))))
    return out


def text_layer(text: str, size: int, color: tuple[int, int, int], weight: str = "regular",
               tracking: float = 0.0) -> Image.Image:
    """``text`` at ``size`` design pixels on a transparent image cropped to its ink (plus air)."""
    face = font(u(size), weight)
    air = u(2)
    if tracking:
        widths = [face.getlength(ch) + tracking * U for ch in text]
        width = int(sum(widths)) + 4 * air
    else:
        width = int(face.getlength(text)) + 4 * air
    ascent, descent = face.getmetrics()
    layer = Image.new("RGBA", (max(width, 1), ascent + descent + 3 * air), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    if tracking:
        x = float(air)
        for ch, w in zip(text, widths):
            draw.text((x, air), ch, font=face, fill=(*color, 255))
            x += w
    else:
        draw.text((air, air), text, font=face, fill=(*color, 255))
    return layer


def paste(frame: Image.Image, layer: Image.Image, xy: tuple[float, float], alpha: float = 1.0) -> None:
    if alpha <= 0.003:
        return
    frame.alpha_composite(with_alpha(layer, alpha), (int(round(xy[0])), int(round(xy[1]))))


def glow(layer: Image.Image, radius: float, strength: float = 1.0) -> Image.Image:
    """A soft halo of an RGBA layer, ``radius`` in design pixels (blurred small for speed)."""
    shrink = 2 * U
    small = layer.resize((max(1, layer.width // shrink), max(1, layer.height // shrink)), Image.BILINEAR)
    halo = small.filter(ImageFilter.GaussianBlur(radius / 2)).resize(layer.size, Image.BILINEAR)
    if strength != 1.0:
        halo.putalpha(halo.getchannel("A").point(lambda v: min(255, int(v * strength))))
    return halo


def grid_backdrop(t: float) -> Image.Image:
    """Dark backdrop with a faint drifting engineering grid and a soft accent bloom."""
    frame = canvas()
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    step, drift = u(64), (t * u(9)) % u(64)
    for x in range(-step, W + step, step):
        draw.line((x + drift, 0, x + drift, H), fill=(255, 255, 255, 10), width=U)
    for y in range(-step, H + step, step):
        draw.line((0, y + drift * 0.5, W, y + drift * 0.5), fill=(255, 255, 255, 10), width=U)
    frame.alpha_composite(layer)
    bloom = Image.new("RGBA", (W // 8, H // 8), (0, 0, 0, 0))
    ImageDraw.Draw(bloom).ellipse((W // 16 - 70, H // 16 - 40, W // 16 + 70, H // 16 + 40),
                                  fill=(*ACCENT, 34))
    frame.alpha_composite(bloom.filter(ImageFilter.GaussianBlur(18)).resize((W, H), Image.BILINEAR))
    return frame


# ------------------------------------------------------------------ chrome

@dataclass(frozen=True)
class Header:
    label: str
    caption: str
    detail: str
    counter: str


@lru_cache(maxsize=256)
def _header_layers(header: Header) -> tuple[Image.Image, ...]:
    pill_text = text_layer(header.label.upper(), 20, ACCENT, "bold", tracking=2.2)
    pill = Image.new("RGBA", (pill_text.width + u(26), u(38)), (0, 0, 0, 0))
    ImageDraw.Draw(pill).rounded_rectangle((0, 0, pill.width - 1, u(38) - 1), u(19), outline=(*ACCENT, 200),
                                           width=u(2), fill=(*ACCENT, 26))
    pill.alpha_composite(pill_text, (u(13), u(6)))
    return (pill, text_layer(header.caption, 42, INK, "regular"),
            text_layer(header.detail, 22, MUTED, "mono"),
            text_layer(header.counter, 24, MUTED, "regular"))


def draw_header(frame: Image.Image, header: Header, t: float, previous: Header | None) -> None:
    """Section pill, caption, detail and counter; a new caption rises in as the old one leaves."""
    pill, caption, detail, counter = _header_layers(header)
    if previous is not None and previous != header and t < 0.22:
        old_pill, old_caption, old_detail, _ = _header_layers(previous)
        fade = 1 - span(t, 0.0, 0.2)
        lift = -u(14) * span(t, 0.0, 0.2)
        if previous.label != header.label:
            paste(frame, old_pill, (CX, SAFE_Y), fade)
        paste(frame, old_caption, (CX, SAFE_Y + u(40) + lift), fade)
        paste(frame, old_detail, (CX, SAFE_Y + u(94) + lift), fade)
    enter = ease_out(span(t, 0.14, 0.6)) if previous != header else 1.0
    pill_enter = enter if previous is None or previous.label != header.label else 1.0
    paste(frame, pill, (CX, SAFE_Y), pill_enter)
    paste(frame, caption, (CX, SAFE_Y + u(40) + u(18) * (1 - enter)), enter)
    paste(frame, detail, (CX, SAFE_Y + u(94) + u(12) * (1 - enter)), enter * 0.95)
    paste(frame, counter, (W - CX - counter.width, SAFE_Y + u(6)))


def draw_progress(frame: Image.Image, progress: float, marks: list[float]) -> None:
    """Thin progress bar under the card, with a tick at each section start."""
    draw = ImageDraw.Draw(frame)
    y, x0, x1 = H - SAFE_Y - u(10), CX, W - CX
    draw.rounded_rectangle((x0, y, x1, y + u(4)), u(2), fill=(*FAINT, 255))
    draw.rounded_rectangle((x0, y, x0 + max(u(4), (x1 - x0) * clamp(progress)), y + u(4)), u(2),
                           fill=(*ACCENT, 255))
    for mark in marks:
        x = x0 + (x1 - x0) * mark
        draw.rectangle((x - u(1), y - u(4), x + u(1), y + u(8)), fill=(*MUTED, 255))


# ------------------------------------------------------------------ cards

def title_card(t: float, duration: float, title: str, subtitle: str, tagline: str) -> Image.Image:
    frame = grid_backdrop(t)
    big = text_layer(title, 132, INK, "bold")
    sub = text_layer(subtitle, 40, INK, "light")
    tag = text_layer(tagline, 24, MUTED, "mono")
    a, b, c = ease_out(span(t, 0.15, 0.9)), ease_out(span(t, 0.55, 1.2)), ease_out(span(t, 0.9, 1.5))
    out = 1 - smooth(span(t, duration - 0.45, duration))
    paste(frame, big, ((W - big.width) / 2, u(360) + u(30) * (1 - a)), a * out)
    line_w = u(560) * smooth(span(t, 0.45, 1.25))
    ImageDraw.Draw(frame).rectangle(((W - line_w) / 2, u(540), (W + line_w) / 2, u(542)),
                                    fill=(*ACCENT, int(255 * out)))
    paste(frame, sub, ((W - sub.width) / 2, u(572) + u(16) * (1 - b)), b * out)
    paste(frame, tag, ((W - tag.width) / 2, u(650)), c * out)
    return frame


def section_card(t: float, duration: float, backdrop: Image.Image, number: str, title: str,
                 subtitle: str) -> Image.Image:
    """Section title over the blurred, receding last frame of what came before."""
    settle = smooth(span(t, 0.0, 0.5))
    back = push(backdrop, 1 + 0.04 * t / duration, (W, H))
    frame = Image.blend(back, canvas(), 0.55 + 0.3 * settle)
    num = text_layer(number, 150, ACCENT, "bold")
    head = text_layer(title, 76, INK, "bold")
    sub = text_layer(subtitle, 34, MUTED, "light")
    a, b, c = ease_out(span(t, 0.15, 0.7)), ease_out(span(t, 0.35, 0.9)), ease_out(span(t, 0.6, 1.1))
    x = u(300)
    paste(frame, num, (x - u(60) * (1 - a), u(340)), a)
    bar_h = u(190) * smooth(span(t, 0.25, 0.8))
    ImageDraw.Draw(frame).rectangle((x + num.width + u(30), u(350), x + num.width + u(34), u(350) + bar_h),
                                    fill=(*ACCENT, 255))
    paste(frame, head, (x + num.width + u(70), u(360) + u(24) * (1 - b)), b)
    paste(frame, sub, (x + num.width + u(72), u(460) + u(16) * (1 - c)), c)
    return frame


def end_card(t: float, duration: float, title: str, subtitle: str, detail: str) -> Image.Image:
    frame = grid_backdrop(t)
    big = text_layer(title, 120, INK, "bold")
    stats = [text_layer(part.strip(), 34, INK, "regular") for part in subtitle.split("|") if part.strip()]
    tail = text_layer(detail, 26, MUTED, "regular")
    a = ease_out(span(t, 0.1, 0.7))
    paste(frame, big, ((W - big.width) / 2, u(330) + u(30) * (1 - a)), a)
    if stats:
        gap = u(40)
        total = sum(s.width for s in stats) + gap * (len(stats) - 1)
        x = (W - total) / 2
        for k, stat in enumerate(stats):
            e = ease_out(span(t, 0.5 + 0.18 * k, 0.95 + 0.18 * k))
            chip = Image.new("RGBA", (stat.width + u(36), stat.height + u(18)), (0, 0, 0, 0))
            ImageDraw.Draw(chip).rounded_rectangle((0, 0, chip.width - 1, chip.height - 1), u(12),
                                                   fill=(*ACCENT, 30), outline=(*ACCENT, 160), width=u(2))
            chip.alpha_composite(stat, (u(18), u(9)))
            paste(frame, chip, (x - u(18), u(520) + u(20) * (1 - e)), e)
            x += stat.width + gap
    paste(frame, tail, ((W - tail.width) / 2, u(640)), ease_out(span(t, 1.1, 1.6)))
    return frame


def push(image: Image.Image, scale: float, size: tuple[int, int], rise: float = 0.5) -> Image.Image:
    """``image`` magnified ``scale`` times around a point ``rise`` of the way down, at ``size``.

    The crop is sampled at sub-pixel precision: a crop rounded to whole pixels makes a slow push
    advance in visible one-pixel steps.
    """
    w, h = image.width / scale, image.height / scale
    x0, y0 = (image.width - w) / 2, (image.height - h) * rise
    return image.resize(size, Image.BICUBIC, box=(x0, y0, x0 + w, y0 + h))


def ken_burns(image: Image.Image, t: float, duration: float, zoom: float = 0.07) -> Image.Image:
    """A slow push into a full-frame still."""
    return push(image, 1 + zoom * smooth(t / duration), (W, H), 0.45)


def vignette() -> Image.Image:
    small = Image.new("L", (192, 108), 0)
    ImageDraw.Draw(small).ellipse((-30, -30, 222, 138), fill=255)
    mask = small.filter(ImageFilter.GaussianBlur(22)).resize((W, H), Image.BILINEAR)
    shade = Image.new("RGBA", (W, H), (0, 0, 0, 150))
    shade.putalpha(mask.point(lambda v: int(150 * (1 - v / 255))))
    return shade


set_resolution("1080p")

__all__ = [
    "RESOLUTIONS", "set_resolution", "U", "u", "W", "H", "CX", "CY", "CW", "CH", "FPS", "BG", "CARD", "INK", "MUTED", "FAINT", "ACCENT",
    "AMBER", "Cam", "Header", "pace", "reading_time", "font", "clamp", "span", "smooth", "ease_out", "back_out",
    "fly", "glide", "fit", "canvas", "place_card", "with_alpha", "text_layer", "paste", "glow",
    "draw_header", "draw_progress", "title_card", "section_card", "end_card", "push", "ken_burns",
    "vignette", "rounded_mask",
]
