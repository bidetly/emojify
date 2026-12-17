"""`/emojify <name> ai: <prompt>`: draw an emoji with AI, preview it privately, add it only on Add."""

from __future__ import annotations

import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import date

from slack_bolt import App

from .genai import GenerateError, ImageGenerator
from .image import Emoji, ImageError, make_emoji
from .uploader import EmojiUploader, UploadError

log = logging.getLogger("emojify.ai")

ADD, REGEN, CANCEL = "emojify_ai_add", "emojify_ai_regen", "emojify_ai_cancel"
PENDING_TTL = 6 * 3600  # previews older than this are forgotten


@dataclass
class Pending:
    name: str
    prompt: str
    user: str
    emoji: Emoji
    file_id: str | None = None
    preview_error: str | None = None
    created: float = field(default_factory=time.time)


def parse_ai(text: str) -> tuple[str, str] | None:
    """'diamond_hands ai: ape holding diamonds' -> ('diamond_hands', 'ape holding diamonds')."""
    lower = text.lower()
    i = lower.find(" ai:")
    if i > 0:
        return text[:i].strip(), text[i + 4:].strip()
    return None


class DailyLimit:
    def __init__(self, per_day: int):
        self.per_day = per_day
        self._day = date.today()
        self._count = 0
        self._lock = threading.Lock()

    def take(self) -> bool:
        with self._lock:
            if date.today() != self._day:
                self._day, self._count = date.today(), 0
            if self.per_day and self._count >= self.per_day:
                return False
            self._count += 1
            return True


def preview_blocks(key: str, p: Pending) -> list[dict]:
    img = {"slack_file": {"id": p.file_id}} if p.file_id else None
    blocks: list[dict] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": f"*`:{p.name}:`*  ·  _{p.prompt}_"}},
    ]
    if img:
        blocks.append({"type": "image", **img, "alt_text": p.prompt[:200]})
        blocks.append({
            "type": "context",
            "elements": [{"type": "image", **img, "alt_text": "in chat"},
                         {"type": "mrkdwn", "text": "← how it looks in a message. Only you can see this."}],
        })
    else:
        why = p.preview_error or "Slack wouldn't take the preview image"
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": f":warning: No preview: {why}"}]})
    blocks.append({
        "type": "actions",
        "elements": [
            {"type": "button", "action_id": ADD, "value": key, "style": "primary",
             "text": {"type": "plain_text", "text": "Add emoji"}},
            {"type": "button", "action_id": REGEN, "value": key,
             "text": {"type": "plain_text", "text": "Regenerate"}},
            {"type": "button", "action_id": CANCEL, "value": key, "style": "danger",
             "text": {"type": "plain_text", "text": "Cancel"}},
        ],
    })
    return blocks


def register(app: App, generator: ImageGenerator, uploader: EmojiUploader, public: bool = True,
             daily_limit: int = 50) -> "AiFlow":
    flow = AiFlow(app, generator, uploader, public, DailyLimit(daily_limit))
    app.action(ADD)(flow.on_add)
    app.action(REGEN)(flow.on_regen)
    app.action(CANCEL)(flow.on_cancel)
    return flow


class AiFlow:
    def __init__(self, app: App, generator: ImageGenerator, uploader: EmojiUploader, public: bool, limit: DailyLimit):
        self.app = app
        self.generator = generator
        self.uploader = uploader
        self.public = public
        self.limit = limit
        self.pending: dict[str, Pending] = {}
        self._lock = threading.Lock()

    # --- helpers -----------------------------------------------------------

    def _draw(self, name: str, prompt: str) -> Emoji:
        if not self.limit.take():
            raise GenerateError(f"hit today's limit of {self.limit.per_day} AI emoji, try again tomorrow")
        t0 = time.monotonic()
        png = self.generator.generate(prompt)
        emoji = make_emoji(png, name)
        log.info("drew :%s: (%r) in %.1fs, %.1f KB", name, prompt, time.monotonic() - t0, len(emoji.data) / 1024)
        return emoji

    def _upload_preview(self, client, p: Pending) -> None:
        """Private file (shared nowhere) so the preview can be shown in an ephemeral message."""
        try:
            resp = client.files_upload_v2(content=p.emoji.data, filename=p.emoji.filename, title=f":{p.name}: preview")
            p.file_id = resp["file"]["id"]
            # Slack needs a moment before a fresh file can be shown in blocks.
            time.sleep(1.5)
        except Exception as e:  # missing files:write etc. Still let them add it blind.
            log.warning("couldn't upload preview for :%s:: %s", p.name, e)
            resp = getattr(e, "response", None)
            if resp is not None and resp.get("error") == "missing_scope":
                p.preview_error = "the app is missing the `files:write` scope. Add it under OAuth & Permissions and reinstall."
            else:
                p.preview_error = "Slack wouldn't take the preview image (see the bot's logs)"

    def _forget(self, client, key: str) -> Pending | None:
        with self._lock:
            p = self.pending.pop(key, None)
        if p and p.file_id:
            try:
                client.files_delete(file=p.file_id)
            except Exception as e:
                log.debug("couldn't delete preview file %s: %s", p.file_id, e)
        return p

    def _store(self, p: Pending) -> str:
        key = secrets.token_urlsafe(9)
        now = time.time()
        with self._lock:
            for k in [k for k, v in self.pending.items() if now - v.created > PENDING_TTL]:
                self.pending.pop(k, None)
            self.pending[key] = p
        return key

    def _show(self, client, respond, p: Pending, replace: bool) -> None:
        self._upload_preview(client, p)
        key = self._store(p)
        text = f"Preview of :{p.name}:"
        try:
            respond(blocks=preview_blocks(key, p), text=text, response_type="ephemeral", replace_original=replace)
        except Exception as e:
            # Most likely the image block wasn't ready yet; retry once after a pause.
            log.info("preview post failed (%s), retrying", e)
            time.sleep(3)
            respond(blocks=preview_blocks(key, p), text=text, response_type="ephemeral", replace_original=replace)

    # --- entry points ------------------------------------------------------

    def start(self, client, respond, user: str, name: str, prompt: str) -> None:
        """Called from the slash command, after it acked."""
        try:
            emoji = self._draw(name, prompt)
        except (GenerateError, ImageError) as e:
            respond(text=f":warning: {e}", response_type="ephemeral", replace_original=False)
            return
        self._show(client, respond, Pending(name, prompt, user, emoji), replace=False)

    def _get(self, body, respond) -> tuple[str, Pending | None]:
        key = body["actions"][0]["value"]
        with self._lock:
            p = self.pending.get(key)
        if p is None:
            respond(text=":hourglass: that preview expired (or the bot restarted). Run the command again.",
                    replace_original=True)
        return key, p

    def on_add(self, ack, body, client, respond):
        ack()
        key, p = self._get(body, respond)
        if not p:
            return
        try:
            self.uploader.add(p.name, p.emoji)
        except UploadError as e:
            # Keep the preview (e.g. a transient error); a taken name needs a new command anyway.
            respond(text=f":warning: {e}", response_type="ephemeral", replace_original=False)
            return
        self._forget(client, key)
        log.info("added AI emoji :%s: for %s", p.name, p.user)
        respond(text=f"Added :{p.name}: `:{p.name}:`", replace_original=True)
        if self.public:
            respond(text=f"<@{p.user}> added :{p.name}: `:{p.name}:` (AI: _{p.prompt}_)",
                    response_type="in_channel", replace_original=False)

    def on_regen(self, ack, body, client, respond):
        ack()
        key, p = self._get(body, respond)
        if not p:
            return
        respond(text=f":art: redrawing `:{p.name}:`…", replace_original=True)
        self._forget(client, key)
        try:
            emoji = self._draw(p.name, p.prompt)
        except (GenerateError, ImageError) as e:
            respond(text=f":warning: {e}", replace_original=True)
            return
        self._show(client, respond, Pending(p.name, p.prompt, p.user, emoji), replace=True)

    def on_cancel(self, ack, body, client, respond):
        ack()
        key = body["actions"][0]["value"]
        self._forget(client, key)
        respond(delete_original=True)
