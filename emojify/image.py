"""Turn any image into something Slack will accept as a custom emoji.

Slack wants PNG, GIF or JPEG, at most 128 px on a side and under 128 KB.
Static images become a square transparent PNG. Animated GIF, WebP and APNG
stay animated and come out as a GIF, shrunk step by step (fewer colours,
fewer frames, smaller size) until they fit.
"""

from __future__ import annotations

import io
from dataclasses import dataclass

from PIL import Image, ImageSequence, UnidentifiedImageError

SIZE = 128
MAX_BYTES = 128 * 1024
MAX_INPUT_PIXELS = 40_000_000  # refuse decompression bombs
MAX_FRAMES = 200
MIN_FRAME_MS = 20  # browsers treat <20ms GIF delays as 100ms; clamp so speed is kept

Image.MAX_IMAGE_PIXELS = MAX_INPUT_PIXELS


class ImageError(Exception):
    """The input can't be turned into an emoji."""


@dataclass(frozen=True)
class Emoji:
    data: bytes
    mimetype: str
    filename: str
    width: int
    height: int
    frames: int

    @property
    def animated(self) -> bool:
        return self.frames > 1


def _open(data: bytes) -> Image.Image:
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Image.DecompressionBombError as e:
        raise ImageError("that image is ridiculously large") from e
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as e:
        raise ImageError("that doesn't look like an image I can read (PNG, GIF, JPEG or WebP)") from e
    return img


def _content_bbox(frames: list[Image.Image]) -> tuple[int, int, int, int] | None:
    """Union of the non-transparent area of all frames, to trim empty borders."""
    box = None
    for f in frames:
        b = f.getchannel("A").getbbox()
        if b is None:
            continue
        box = b if box is None else (min(box[0], b[0]), min(box[1], b[1]), max(box[2], b[2]), max(box[3], b[3]))
    return box


def _fit(frame: Image.Image, box: tuple[int, int, int, int] | None, size: int, pad: bool) -> Image.Image:
    if box:
        frame = frame.crop(box)
    w, h = frame.size
    scale = min(size / w, size / h, 1.0) if not pad else min(size / w, size / h)
    # Only enlarge tiny images a little (pixel art stays crisp with NEAREST).
    if scale > 1:
        resample = Image.Resampling.NEAREST
    else:
        resample = Image.Resampling.LANCZOS
    nw, nh = max(1, round(w * scale)), max(1, round(h * scale))
    frame = frame.resize((nw, nh), resample)
    if not pad:
        return frame
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    canvas.paste(frame, ((size - nw) // 2, (size - nh) // 2))
    return canvas


def _png(frame: Image.Image) -> bytes:
    out = io.BytesIO()
    frame.save(out, "PNG", optimize=True)
    return out.getvalue()


def _gif(frames: list[Image.Image], durations: list[int], colors: int) -> bytes:
    pal = []
    for f in frames:
        # GIF has 1-bit alpha: threshold it, and give transparent pixels their own palette slot.
        clear = f.getchannel("A").point(lambda a: 255 if a < 128 else 0)
        p = f.convert("RGB").quantize(colors=colors - 1, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
        palette = p.getpalette() or []
        ti = len(palette) // 3
        p.putpalette(palette + [0, 0, 0])
        p.paste(ti, mask=clear)
        p.info["transparency"] = ti
        pal.append(p)
    out = io.BytesIO()
    pal[0].save(
        out,
        "GIF",
        save_all=True,
        append_images=pal[1:],
        duration=durations,
        loop=0,
        disposal=2,
        optimize=False,
    )
    return out.getvalue()


def _drop_frames(frames: list[Image.Image], durations: list[int], keep_every: int) -> tuple[list, list]:
    if keep_every <= 1:
        return frames, durations
    out_f, out_d = [], []
    for i in range(0, len(frames), keep_every):
        out_f.append(frames[i])
        out_d.append(sum(durations[i : i + keep_every]))
    return out_f, out_d


def _candidates():
    for size in (SIZE, 112, 96, 80, 64):
        for keep_every in (1, 2, 3, 4):
            for colors in (256, 128, 64, 32):
                yield size, keep_every, colors


def _cost(size: int, keep_every: int, colors: int) -> float:
    """Rough relative GIF size for a set of settings (1.0 = full quality)."""
    bits = {256: 1.0, 128: 0.88, 64: 0.75, 32: 0.63}[colors]
    return (size / SIZE) ** 2 / keep_every * bits


def make_emoji(data: bytes, name: str = "emoji", max_bytes: int = MAX_BYTES, pad: bool = True) -> Emoji:
    """Resize/convert raw image bytes into an emoji Slack will accept."""
    img = _open(data)
    n_frames = getattr(img, "n_frames", 1)

    if n_frames <= 1:
        frame = img.convert("RGBA")
        out = _fit(frame, _content_bbox([frame]), SIZE, pad)
        png = _png(out)
        if len(png) > max_bytes:  # practically impossible at 128px, but be safe
            png = _png(out.quantize(colors=256).convert("RGBA"))
        if len(png) > max_bytes:
            raise ImageError("couldn't get the image under Slack's size limit")
        return Emoji(png, "image/png", f"{name}.png", out.width, out.height, 1)

    frames: list[Image.Image] = []
    durations: list[int] = []
    for i, f in enumerate(ImageSequence.Iterator(img)):
        if i >= MAX_FRAMES:
            break
        frames.append(f.convert("RGBA"))
        durations.append(max(MIN_FRAME_MS, int(f.info.get("duration") or img.info.get("duration") or 100)))
    box = _content_bbox(frames)

    # Cheapest quality loss first: colours, then frames, then size. Each try
    # also tells us roughly how far off we are, so hopeless steps are skipped.
    budget = float("inf")  # max "cost" (relative to full quality) worth trying
    fitted_cache: dict[int, list[Image.Image]] = {}
    for size, keep_every, colors in _candidates():
        cost = _cost(size, keep_every, colors)
        if cost > budget:
            continue
        fitted = fitted_cache.setdefault(size, [_fit(f, box, size, pad) for f in frames])
        fs, ds = _drop_frames(fitted, durations, keep_every)
        gif = _gif(fs, ds, colors)
        if len(gif) <= max_bytes:
            return Emoji(gif, "image/gif", f"{name}.gif", fs[0].width, fs[0].height, len(fs))
        budget = min(budget, cost * max_bytes / len(gif) * 1.15)
    raise ImageError("that animation is too big to squeeze under Slack's 128 KB limit, try a shorter clip")
