"""Download an image from a URL or from Slack, safely.

The bot runs on a home network and anyone in the workspace can hand it a URL,
so it refuses anything that resolves to a private, loopback or link-local
address (no poking at the router or the NAS UI), follows redirects by hand so
every hop is checked, and stops reading after MAX_DOWNLOAD bytes.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from urllib.parse import urljoin, urlsplit

import httpx

MAX_DOWNLOAD = 25 * 1024 * 1024
MAX_REDIRECTS = 5
TIMEOUT = httpx.Timeout(15.0, connect=5.0)
USER_AGENT = "emojify-slack-bot/1.0 (+https://github.com/bidetly/emojify)"
# Hosts where the bot token is needed to read a file someone shared in Slack.
SLACK_FILE_HOSTS = ("files.slack.com",)


class FetchError(Exception):
    """The image couldn't be downloaded."""


def clean_url(text: str) -> str:
    """Slack may wrap links as <https://x|label>; strip that."""
    text = text.strip()
    m = re.fullmatch(r"<([^|>]+)(\|[^>]*)?>", text)
    return m.group(1) if m else text


def looks_like_url(text: str) -> bool:
    return bool(re.match(r"^<?https?://", text.strip(), re.I))


def _check_host(host: str, port: int) -> None:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise FetchError(f"couldn't resolve `{host}`") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise FetchError(f"`{host}` points at a private address, so I won't fetch it")


class Fetcher:
    def __init__(self, bot_token: str | None = None, client: httpx.Client | None = None, check_hosts: bool = True):
        self._bot_token = bot_token
        self._client = client or httpx.Client(timeout=TIMEOUT, headers={"User-Agent": USER_AGENT})
        self._check_hosts = check_hosts

    def get(self, url: str) -> tuple[bytes, str]:
        """Return (body, content_type)."""
        url = clean_url(url)
        for _ in range(MAX_REDIRECTS + 1):
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                raise FetchError("that isn't an http(s) link")
            if self._check_hosts:
                _check_host(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
            headers = {}
            if self._bot_token and parts.scheme == "https" and parts.hostname in SLACK_FILE_HOSTS:
                headers["Authorization"] = f"Bearer {self._bot_token}"
            try:
                with self._client.stream("GET", url, headers=headers, follow_redirects=False) as r:
                    if r.is_redirect:
                        url = urljoin(url, r.headers.get("location", ""))
                        continue
                    if r.status_code != 200:
                        raise FetchError(f"the link returned HTTP {r.status_code}")
                    length = int(r.headers.get("content-length") or 0)
                    if length > MAX_DOWNLOAD:
                        raise FetchError("that file is too big (over 25 MB)")
                    body = bytearray()
                    for chunk in r.iter_bytes():
                        body += chunk
                        if len(body) > MAX_DOWNLOAD:
                            raise FetchError("that file is too big (over 25 MB)")
                    ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
                    if ctype.startswith("text/html") and parts.hostname in SLACK_FILE_HOSTS:
                        raise FetchError("Slack wouldn't hand me that file (is the bot missing `files:read`?)")
                    return bytes(body), ctype
            except httpx.HTTPError as e:
                raise FetchError(f"couldn't download that: {e.__class__.__name__}") from e
        raise FetchError("too many redirects")
