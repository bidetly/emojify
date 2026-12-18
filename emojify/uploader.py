"""Add custom emoji through Slack's web-client endpoint.

Slack has no public API for this outside Enterprise Grid (`admin.emoji.add`),
so this calls `emoji.add` the same way the Slack web app does when you upload
an emoji by hand: a browser session token (xoxc-...) plus the `d` cookie.
It's undocumented and can change, and the token dies when that browser
session logs out.
"""

from __future__ import annotations

import logging
import re

import httpx

from .image import Emoji

log = logging.getLogger("emojify.uploader")

NAME_MAX = 100

ERRORS = {
    "error_name_taken": "there's already an emoji called `:{name}:`",
    "error_name_taken_i18n": "`:{name}:` is already a built-in emoji",
    "invalid_name": "`{name}` isn't a valid emoji name",
    "invalid_name_required": "`{name}` isn't a valid emoji name",
    "error_bad_name_i18n": "`{name}` isn't a valid emoji name",
    "too_many_frames": "that animation has too many frames for Slack",
    "resized_but_still_too_large": "Slack says the image is still too large",
    "error_too_big": "Slack says the image is too large",
    "error_bad_upload": "Slack couldn't read the converted image",
    "no_permission": "the account behind the bot isn't allowed to add emoji in this workspace",
    "ratelimited": "Slack is rate limiting emoji uploads, try again in a minute",
    "invalid_auth": "the bot's Slack session token has expired, it needs a fresh one (see the README)",
    "not_authed": "the bot's Slack session token is missing or expired (see the README)",
    "token_revoked": "the bot's Slack session token was revoked, it needs a fresh one (see the README)",
}


class UploadError(Exception):
    """Slack refused the emoji."""

    def __init__(self, message: str, code: str = ""):
        super().__init__(message)
        self.code = code


def normalize_name(raw: str) -> str:
    """':Party Parrot:' -> 'party_parrot'. Slack allows lowercase letters, digits, _ and -."""
    name = raw.strip().strip(":").lower()
    name = re.sub(r"\s+", "_", name)
    name = re.sub(r"[^a-z0-9_\-]", "", name)
    return name[:NAME_MAX]


def valid_name(name: str) -> bool:
    return bool(name) and len(name) <= NAME_MAX and re.fullmatch(r"[a-z0-9_\-]+", name) is not None


class EmojiUploader:
    def __init__(self, workspace_url: str, token: str, cookie: str, client: httpx.Client | None = None):
        self.base = workspace_url.rstrip("/") + "/api/"
        self._token = token
        # Accept either the bare cookie value or "d=..."
        cookie = cookie.strip()
        if cookie.startswith("d="):
            cookie = cookie[2:]
        self._client = client or httpx.Client(timeout=30.0, headers={"Cookie": f"d={cookie}"})

    def _post(self, method: str, data: dict, files: dict | None = None) -> dict:
        try:
            r = self._client.post(self.base + method, data={"token": self._token, **data}, files=files)
        except httpx.HTTPError as e:
            raise UploadError(f"couldn't reach Slack: {e.__class__.__name__}") from e
        if r.status_code == 429:
            raise UploadError(ERRORS["ratelimited"], "ratelimited")
        try:
            body = r.json()
        except ValueError as e:
            raise UploadError(f"Slack returned HTTP {r.status_code} with no JSON") from e
        return body

    def whoami(self) -> dict:
        """auth.test with the session token: proves the token+cookie still work."""
        body = self._post("auth.test", {})
        if not body.get("ok"):
            code = body.get("error", "unknown")
            raise UploadError(ERRORS.get(code, f"Slack said `{code}`"), code)
        return body

    def emoji_url(self, name: str) -> str:
        """Image URL of an existing custom emoji (follows aliases)."""
        body = self._post("emoji.list", {})
        if not body.get("ok"):
            code = body.get("error", "unknown")
            raise UploadError(ERRORS.get(code, f"Slack said `{code}`").format(name=name), code)
        emoji = body.get("emoji") or {}
        seen = set()
        url = emoji.get(name)
        while url and url.startswith("alias:") and url not in seen:
            seen.add(url)
            url = emoji.get(url[6:])
        if not url:
            raise UploadError(f"there's no custom emoji called `:{name}:` (built-in emoji can't be used as a starter)")
        return url

    def add(self, name: str, emoji: Emoji) -> None:
        body = self._post(
            "emoji.add",
            {"mode": "data", "name": name},
            files={"image": (emoji.filename, emoji.data, emoji.mimetype)},
        )
        if body.get("ok"):
            return
        code = body.get("error", "unknown")
        log.warning("emoji.add failed for %s: %s", name, body)
        raise UploadError(ERRORS.get(code, f"Slack said `{code}`").format(name=name), code)
