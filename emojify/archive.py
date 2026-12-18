"""Keep a copy of every emoji the bot adds in S3, with a small JSON record.

Layout in the bucket (S3_PREFIX defaults to "emojify/"):
    emojify/2026/12/18/20261218T013559Z-party_parrot.gif    the image exactly as uploaded to Slack
    emojify/2026/12/18/20261218T013559Z-party_parrot.json   who, where, how (see Record)

The gallery keeps all records in memory: loaded once at startup, then appended
to as emoji are added, so browsing never re-lists the bucket.
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

from .image import Emoji

log = logging.getLogger("emojify.archive")


@dataclass
class Record:
    name: str
    created_at: str
    image_key: str
    content_type: str
    width: int
    height: int
    frames: int
    bytes: int
    source: str  # "url", "upload", "message", "ai"
    user_id: str = ""
    user_name: str = ""
    channel_id: str = ""
    channel_name: str = ""
    prompt: str | None = None
    model: str | None = None
    source_url: str | None = None
    version: str = ""
    extra: dict = field(default_factory=dict)


@dataclass
class Context:
    """Who asked, and where. Filled from the Slack payload."""
    user_id: str = ""
    user_name: str = ""
    channel_id: str = ""
    channel_name: str = ""

    @classmethod
    def from_command(cls, c: dict) -> "Context":
        return cls(c.get("user_id", ""), c.get("user_name", ""), c.get("channel_id", ""), c.get("channel_name", ""))

    @classmethod
    def from_payload(cls, body: dict) -> "Context":
        u, ch = body.get("user") or {}, body.get("channel") or {}
        return cls(u.get("id", ""), u.get("username") or u.get("name", ""), ch.get("id", ""), ch.get("name", ""))

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict | None) -> "Context":
        d = d or {}
        return cls(**{k: d.get(k, "") for k in ("user_id", "user_name", "channel_id", "channel_name")})


class Archive:
    def __init__(self, bucket: str, prefix: str = "emojify/", client=None, region: str | None = None,
                 version: str = ""):
        if client is None:
            import boto3  # only needed when the archive is turned on

            client = boto3.client("s3", region_name=region)
        self.s3 = client
        self.bucket = bucket
        self.prefix = prefix if prefix.endswith("/") or not prefix else prefix + "/"
        self.version = version
        self._records: list[Record] = []
        self._lock = threading.Lock()

    # --- writing ---------------------------------------------------------------

    def save(self, name: str, emoji: Emoji, ctx: Context, source: str, prompt: str | None = None,
             model: str | None = None, source_url: str | None = None) -> Record | None:
        """Best effort: never let an archive problem break adding an emoji."""
        now = datetime.now(timezone.utc)
        stem = f"{self.prefix}{now:%Y/%m/%d}/{now:%Y%m%dT%H%M%SZ}-{name}"
        ext = emoji.filename.rsplit(".", 1)[-1]
        rec = Record(
            name=name, created_at=now.isoformat(timespec="seconds"), image_key=f"{stem}.{ext}",
            content_type=emoji.mimetype, width=emoji.width, height=emoji.height, frames=emoji.frames,
            bytes=len(emoji.data), source=source, user_id=ctx.user_id, user_name=ctx.user_name,
            channel_id=ctx.channel_id, channel_name=ctx.channel_name, prompt=prompt, model=model,
            # Slack file links are private and expire; only keep real web links.
            source_url=source_url if source_url and "slack.com" not in source_url else None,
            version=self.version,
        )
        try:
            self.s3.put_object(Bucket=self.bucket, Key=rec.image_key, Body=emoji.data,
                               ContentType=emoji.mimetype, CacheControl="public, max-age=31536000, immutable")
            self.s3.put_object(Bucket=self.bucket, Key=f"{stem}.json", ContentType="application/json",
                               Body=json.dumps(asdict(rec), indent=2).encode())
        except Exception:
            log.exception("couldn't archive :%s: to s3://%s", name, self.bucket)
            return None
        with self._lock:
            self._records.append(rec)
        log.info("archived :%s: to s3://%s/%s", name, self.bucket, rec.image_key)
        return rec

    # --- reading ---------------------------------------------------------------

    def load(self) -> int:
        """Read every record from the bucket (called once, at startup)."""
        records: list[Record] = []
        paginator = self.s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.bucket, Prefix=self.prefix):
            for obj in page.get("Contents") or []:
                if not obj["Key"].endswith(".json"):
                    continue
                try:
                    body = self.s3.get_object(Bucket=self.bucket, Key=obj["Key"])["Body"].read()
                    d = json.loads(body)
                    known = {k: d[k] for k in Record.__dataclass_fields__ if k in d}
                    records.append(Record(**known))
                except Exception as e:
                    log.warning("skipping unreadable record %s: %s", obj["Key"], e)
        records.sort(key=lambda r: r.created_at)
        with self._lock:
            self._records = records
        return len(records)

    def records(self) -> list[Record]:
        with self._lock:
            return list(self._records)

    def image(self, key: str) -> tuple[bytes, str] | None:
        """Image bytes for a key that belongs to a known record (nothing else in the bucket is served)."""
        with self._lock:
            rec = next((r for r in self._records if r.image_key == key), None)
        if rec is None:
            return None
        obj = self.s3.get_object(Bucket=self.bucket, Key=key)
        return obj["Body"].read(), rec.content_type
