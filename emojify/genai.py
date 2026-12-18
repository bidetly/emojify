"""Generate emoji artwork from a text prompt with OpenAI's image API."""

from __future__ import annotations

import base64
import io
import logging

import httpx
from PIL import Image, ImageDraw

log = logging.getLogger("emojify.genai")

API_URL = "https://api.openai.com/v1/images/generations"
EDIT_URL = "https://api.openai.com/v1/images/edits"
STARTER_MAX = 1024  # px; starter images are shrunk to this before sending
DEFAULT_MODEL = "gpt-image-2.6-flare"

STYLE = (
    "A single custom Slack emoji of: {prompt}. "
    "One bold, simple subject, centered and filling most of the frame, thick clean outlines, "
    "high contrast, flat colours, still readable at 32x32 pixels. "
    "No text or lettering unless the description asks for it. No border, no frame, no drop shadow. "
    "{background}"
)
EDIT_STYLE = (
    "Turn the attached image into a single custom Slack emoji: {prompt}. "
    "Keep what makes the original recognisable. One bold, simple subject, centered and filling most of the "
    "frame, thick clean outlines, high contrast, still readable at 32x32 pixels. "
    "No text or lettering unless the description asks for it. No border, no frame. "
    "{background}"
)
BG_TRANSPARENT = "Transparent background."
BG_PLAIN = "Plain solid white background."


class GenerateError(Exception):
    """The image model couldn't make an image."""


class ImageGenerator:
    def __init__(self, api_key: str, model: str = DEFAULT_MODEL, quality: str = "low",
                 client: httpx.Client | None = None):
        self.model = model
        self.quality = quality
        self._client = client or httpx.Client(
            timeout=httpx.Timeout(180.0, connect=10.0),
            headers={"Authorization": f"Bearer {api_key}"},
        )
        self._transparent_ok = True  # flips off if the model rejects background=transparent

    def _request(self, prompt: str, transparent: bool, starter: str | None = None) -> httpx.Response:
        style = EDIT_STYLE if starter else STYLE
        body = {
            "model": self.model,
            "prompt": style.format(prompt=prompt, background=BG_TRANSPARENT if transparent else BG_PLAIN),
            "size": "1024x1024",
            "quality": self.quality,
            "output_format": "png",
            "n": 1,
        }
        if transparent:
            body["background"] = "transparent"
        if starter:
            body["images"] = [{"image_url": starter}]
        try:
            return self._client.post(EDIT_URL if starter else API_URL, json=body)
        except httpx.TimeoutException as e:
            raise GenerateError("the image model took too long, try again") from e
        except httpx.HTTPError as e:
            raise GenerateError(f"couldn't reach OpenAI: {e.__class__.__name__}") from e

    def generate(self, prompt: str, starter: bytes | None = None) -> bytes:
        """Returns PNG bytes, with a transparent background when possible.

        With a starter image the model edits that image instead of drawing from scratch.
        """
        data_url = starter_data_url(starter) if starter else None
        r = self._request(prompt, self._transparent_ok, data_url)
        if r.status_code == 400 and self._transparent_ok and "background" in r.text.lower():
            log.info("%s rejected background=transparent; using a plain background and cutting it out", self.model)
            self._transparent_ok = False
            r = self._request(prompt, False, data_url)
        if r.status_code != 200:
            raise GenerateError(_explain(r))
        try:
            png = base64.b64decode(r.json()["data"][0]["b64_json"])
        except (KeyError, IndexError, ValueError, TypeError) as e:
            raise GenerateError("OpenAI sent back something that wasn't an image") from e
        return png if self._transparent_ok else remove_background(png)


def _explain(r: httpx.Response) -> str:
    try:
        err = r.json().get("error") or {}
    except ValueError:
        err = {}
    code = (err.get("code") or "").lower()
    msg = err.get("message") or f"HTTP {r.status_code}"
    if r.status_code == 401:
        return "OpenAI rejected the API key (check OPENAI_API_KEY)"
    if r.status_code == 429 or code in ("rate_limit_exceeded", "insufficient_quota", "billing_hard_limit_reached"):
        return f"OpenAI says no: {msg} (out of credit or rate limited)"
    if "moderation" in code or "safety" in code or "content_policy" in code:
        return "OpenAI's safety filter refused that prompt, try wording it differently"
    if r.status_code == 403 and "verif" in msg.lower():
        return "OpenAI wants the organization verified before it will generate images (platform.openai.com → Settings → Organization)"
    log.warning("OpenAI image error %s: %s", r.status_code, r.text[:500])
    return f"OpenAI error: {msg}"


def starter_data_url(data: bytes) -> str:
    """Any image (PNG/JPEG/GIF/WebP, first frame if animated) -> a PNG data URL, at most STARTER_MAX px."""
    try:
        img = Image.open(io.BytesIO(data))
        img.seek(0)
        img = img.convert("RGBA")
    except Exception as e:
        raise GenerateError("couldn't read the starter image (PNG, GIF, JPEG or WebP)") from e
    img.thumbnail((STARTER_MAX, STARTER_MAX), Image.Resampling.LANCZOS)
    if max(img.size) < 256:  # tiny emoji: give the model something to look at
        scale = 512 // max(img.size)
        img = img.resize((img.width * scale, img.height * scale), Image.Resampling.NEAREST)
    out = io.BytesIO()
    img.save(out, "PNG")
    return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode()


def remove_background(png: bytes, tolerance: int = 40) -> bytes:
    """Make a plain background transparent by flood-filling from the edges."""
    img = Image.open(io.BytesIO(png)).convert("RGBA")
    w, h = img.size
    seeds = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1), (w // 2, 0), (w // 2, h - 1), (0, h // 2), (w - 1, h // 2)]
    for x, y in seeds:
        if img.getpixel((x, y))[3] == 0:
            continue
        ImageDraw.floodfill(img, (x, y), (0, 0, 0, 0), thresh=tolerance)
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()
