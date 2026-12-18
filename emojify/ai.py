"""`/emojify <name> ai: <prompt>`: draw an emoji with AI, preview it privately, add it only on Add.

The preview lives in a modal. A modal is posted with the bot's own token, which
is what lets Slack show the privately uploaded preview image (a message sent
through a slash command's response_url can't reference the bot's private
files). The modal opens right away with a "drawing…" screen, because the
command's trigger_id expires after 3 seconds, and is updated once the image
is ready.
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import date

from slack_bolt import App
from slack_sdk.webhook import WebhookClient

from .archive import Archive, Context
from .fetch import clean_url, looks_like_url
from .genai import GenerateError, ImageGenerator
from .image import Emoji, ImageError, make_emoji
from .uploader import EmojiUploader, UploadError, normalize_name, valid_name

log = logging.getLogger("emojify.ai")

MODAL = "emojify_ai_modal"
REGEN = "emojify_ai_regen"
PENDING_TTL = 6 * 3600  # previews older than this are forgotten
ADD_WAIT = 2.5  # seconds we can spend on emoji.add before Slack wants the modal answered


@dataclass
class Pending:
    name: str
    prompt: str
    user: str
    response_url: str
    emoji: Emoji | None = None
    file_id: str | None = None
    preview_error: str | None = None
    starter_ref: str | None = None  # --from: a link or an existing emoji name
    starter: bytes | None = None  # its image, fetched once
    ctx: Context = field(default_factory=Context)
    created: float = field(default_factory=time.time)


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

    def give_back(self) -> None:
        with self._lock:
            self._count = max(0, self._count - 1)


# --- views -------------------------------------------------------------------

def _modal(key: str, blocks: list[dict], submit: str | None = None, close: str = "Cancel") -> dict:
    view = {
        "type": "modal",
        "callback_id": MODAL,
        "title": {"type": "plain_text", "text": "Emojify AI"},
        "close": {"type": "plain_text", "text": close},
        "notify_on_close": True,
        "private_metadata": json.dumps({"key": key}),
        "blocks": blocks,
    }
    if submit:
        view["submit"] = {"type": "plain_text", "text": submit}
    return view


def loading_view(key: str, p: Pending, verb: str = "Drawing") -> dict:
    return _modal(key, [
        # Plain text on purpose: mrkdwn bold/italic around a user's prompt can leave stray "*" or "_".
        {"type": "section", "text": {"type": "plain_text", "text": f"🎨 {verb} :{p.name}: …", "emoji": False}},
        {"type": "section", "text": {"type": "plain_text", "text": p.prompt[:2900], "emoji": False}},
    ] + ([
        {"type": "context", "elements": [{"type": "plain_text", "text": f"Starting from: {p.starter_ref[:200]}", "emoji": False}]},
    ] if p.starter_ref else []) + [
        {"type": "context", "elements": [{"type": "mrkdwn", "text": "Takes 10–30 seconds. Closing this throws the drawing away."}]},
    ])


def _prompt_input(p: Pending) -> dict:
    return {
        "type": "input",
        "block_id": "prompt",
        "label": {"type": "plain_text", "text": "What to draw"},
        "element": {"type": "plain_text_input", "action_id": "value", "initial_value": p.prompt,
                    "multiline": True, "max_length": 1000},
    }


def _starter_input(p: Pending) -> dict:
    el = {"type": "plain_text_input", "action_id": "value", "max_length": 2000,
          "placeholder": {"type": "plain_text", "text": "an image link, or an emoji name like party_parrot"}}
    if p.starter_ref:
        el["initial_value"] = p.starter_ref
    return {
        "type": "input",
        "block_id": "from",
        "optional": True,
        "label": {"type": "plain_text", "text": "Start from (optional)"},
        "element": el,
        "hint": {"type": "plain_text", "text": "AI edits this image instead of drawing from scratch."},
    }


def error_view(key: str, p: Pending, message: str) -> dict:
    # Submitting this view redraws (see on_submit), so the prompt can be fixed first.
    return _modal(key, [
        {"type": "section", "text": {"type": "mrkdwn", "text": f":warning: {message}"}},
        _prompt_input(p),
        _starter_input(p),
    ], submit="Try again", close="Close")


def preview_view(key: str, p: Pending) -> dict:
    blocks: list[dict] = [
        {
            "type": "input",
            "block_id": "name",
            "label": {"type": "plain_text", "text": "Emoji name"},
            "element": {"type": "plain_text_input", "action_id": "value", "initial_value": p.name, "max_length": 100},
        },
    ]
    if p.file_id:
        img = {"slack_file": {"id": p.file_id}}
        blocks.append({"type": "image", **img, "alt_text": p.prompt[:200]})
        blocks.append({
            "type": "context",
            "elements": [{"type": "image", **img, "alt_text": "in chat"},
                         {"type": "mrkdwn", "text": "← about how big it looks in a message"}],
        })
    else:
        why = p.preview_error or "Slack wouldn't show the preview image"
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": f":warning: No preview: {why}"}]})
    blocks.append(_prompt_input(p))
    blocks.append(_starter_input(p))
    blocks.append({"type": "actions", "elements": [
        {"type": "button", "action_id": REGEN, "value": key, "text": {"type": "plain_text", "text": "Regenerate"}},
    ]})
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn",
                   "text": "Edit what to draw and hit *Regenerate* to try again, or *Add emoji* to keep this one."}]})
    return _modal(key, blocks, submit="Add emoji")


def typed(view: dict, block: str) -> str | None:
    """What the user currently has in an input block of the modal."""
    v = (((view.get("state") or {}).get("values") or {}).get(block) or {}).get("value") or {}
    return (v.get("value") or "").strip() or None


# --- flow ----------------------------------------------------------------------

def register(app: App, generator: ImageGenerator, uploader: EmojiUploader, public: bool = True,
             daily_limit: int = 50, archive: Archive | None = None, fetch_starter=None) -> "AiFlow":
    flow = AiFlow(generator, uploader, public, DailyLimit(daily_limit))
    flow.archive = archive
    flow.fetch_starter = fetch_starter
    app.action(REGEN)(flow.on_regen)
    app.view_submission(MODAL)(flow.on_submit)
    app.view_closed(MODAL)(flow.on_closed)
    return flow


class AiFlow:
    def __init__(self, generator: ImageGenerator, uploader: EmojiUploader, public: bool, limit: DailyLimit):
        self.generator = generator
        self.uploader = uploader
        self.public = public
        self.limit = limit
        self.pending: dict[str, Pending] = {}
        self.archive: Archive | None = None
        self.fetch_starter = None  # ref -> image bytes; raises with a user-facing message
        self._lock = threading.Lock()

    def _store(self, p: Pending) -> str:
        key = secrets.token_urlsafe(9)
        now = time.time()
        with self._lock:
            for k in [k for k, v in self.pending.items() if now - v.created > PENDING_TTL]:
                self.pending.pop(k, None)
            self.pending[key] = p
        return key

    def _get(self, key: str) -> Pending | None:
        with self._lock:
            return self.pending.get(key)

    def _delete_file(self, client, p: Pending) -> None:
        if p.file_id:
            fid, p.file_id = p.file_id, None
            try:
                client.files_delete(file=fid)
            except Exception as e:
                log.info("couldn't delete preview file %s: %s", fid, e)

    def _forget(self, client, key: str) -> None:
        with self._lock:
            p = self.pending.pop(key, None)
        if p:
            self._delete_file(client, p)

    def _update(self, client, view_id: str, view: dict, what: str) -> bool:
        try:
            client.views_update(view_id=view_id, view=view)
            return True
        except Exception as e:
            resp = getattr(e, "response", None)
            log.warning("Slack refused %s: %s", what, resp.data if resp is not None else e)
            return False

    def _draw_and_show(self, client, key: str, p: Pending, view_id: str) -> None:
        """Generate, upload the private preview file, and swap it into the modal."""
        took = False
        try:
            if not self.limit.take():
                raise GenerateError(f"hit today's limit of {self.limit.per_day} AI emoji, try again tomorrow")
            took = True
            if p.starter_ref and p.starter is None:
                if self.fetch_starter is None:
                    raise GenerateError("starter images aren't available")
                try:
                    p.starter = self.fetch_starter(p.starter_ref)
                except Exception as e:
                    raise GenerateError(f"couldn't get the starter image: {e}") from e
            t0 = time.monotonic()
            png = self.generator.generate(p.prompt, p.starter)
            p.emoji = make_emoji(png, p.name)
            log.info("drew :%s: (%r) in %.1fs, %.1f KB", p.name, p.prompt, time.monotonic() - t0,
                     len(p.emoji.data) / 1024)
        except (GenerateError, ImageError) as e:
            if took:
                self.limit.give_back()  # failed drawings don't count against the day's limit
            log.info("AI emoji :%s: failed: %s", p.name, e)
            self._update(client, view_id, error_view(key, p, str(e)), "the error view")
            return

        if self._get(key) is not p:  # they closed the window while it was drawing
            log.info("preview of :%s: was closed before it was ready", p.name)
            return
        try:
            resp = client.files_upload_v2(content=p.emoji.data, filename=p.emoji.filename,
                                          title=f":{p.name}: preview")
            p.file_id = resp["file"]["id"]
            p.preview_error = None
            log.info("uploaded preview of :%s: as %s", p.name, p.file_id)
        except Exception as e:
            resp = getattr(e, "response", None)
            log.warning("couldn't upload preview for :%s:: %s", p.name, resp.data if resp is not None else e)
            if resp is not None and resp.get("error") == "missing_scope":
                p.preview_error = "the app is missing the `files:write` scope (add it and reinstall the app)"
            else:
                p.preview_error = "couldn't upload the preview image (see the bot's logs)"

        # A brand-new file isn't always displayable yet; Slack then rejects the
        # view as invalid. Retry a few times, then show the preview without it.
        for delay in (1, 2, 3, 5):
            time.sleep(delay)
            if self._update(client, view_id, preview_view(key, p), f"the preview of :{p.name}:"):
                return
            if not p.file_id or self._get(key) is not p:
                break
        if self._get(key) is not p:
            self._delete_file(client, p)
            return
        if p.file_id:
            self._delete_file(client, p)
            p.preview_error = "Slack wouldn't display the preview image (see the bot's logs)"
            if self._update(client, view_id, preview_view(key, p), f"the imageless preview of :{p.name}:"):
                return
        WebhookClient(p.response_url).send(
            text=f":warning: couldn't show the preview of `:{p.name}:`, check the bot's logs",
            response_type="ephemeral")

    # --- entry points ------------------------------------------------------------

    def start(self, client, trigger_id: str, response_url: str, user: str, name: str, prompt: str,
              ctx: Context | None = None, starter_ref: str | None = None) -> None:
        """Called from the slash command right after ack(): opens the modal, then draws."""
        p = Pending(name, prompt, user, response_url, ctx=ctx or Context(user_id=user), starter_ref=starter_ref)
        key = self._store(p)
        try:
            resp = client.views_open(trigger_id=trigger_id, view=loading_view(key, p))
            view_id = resp["view"]["id"]
        except Exception:
            log.exception("couldn't open the AI modal for :%s:", name)
            self._forget(client, key)
            WebhookClient(response_url).send(text=":warning: couldn't open the preview window, try again",
                                             response_type="ephemeral")
            return
        self._run(client, key, p, view_id)

    def start_in_view(self, ack, client, view_id: str, response_url: str, user: str, name: str, prompt: str,
                      ctx: Context | None, starter_ref: str | None) -> None:
        """From another modal's submit (e.g. upload form + AI prompt): turn that modal into the AI one."""
        p = Pending(name, prompt, user, response_url, ctx=ctx or Context(user_id=user), starter_ref=starter_ref)
        key = self._store(p)
        ack(response_action="update", view=loading_view(key, p))
        self._run(client, key, p, view_id)

    def _run(self, client, key: str, p: Pending, view_id: str) -> None:
        name = p.name
        try:
            self._draw_and_show(client, key, p, view_id)
        except Exception:
            log.exception("AI emoji :%s: crashed", name)
            self._update(client, view_id, error_view(key, p, "something broke, check the bot's logs"), "the error view")

    def on_regen(self, ack, body, client):
        ack()
        key = body["actions"][0]["value"]
        view_id = body["view"]["id"]
        p = self._get(key)
        if p is None:
            self._update(client, view_id, _modal(key, [{"type": "section", "text": {"type": "mrkdwn",
                         "text": ":hourglass: This preview expired (or the bot restarted). Run the command again."}}],
                         close="Close"), "the expired view")
            return
        self._take_edits(p, body["view"])
        self._update(client, view_id, loading_view(key, p, "Redrawing"), "the loading view")
        self._redraw(client, key, p, view_id)

    def _take_edits(self, p: Pending, view: dict) -> None:
        """Keep the name and prompt they typed into the modal."""
        name = typed(view, "name")
        if name and valid_name(normalize_name(name)):
            p.name = normalize_name(name)
        prompt = typed(view, "prompt")
        if prompt:
            p.prompt = prompt
        state = (view.get("state") or {}).get("values") or {}
        if "from" in state:  # only views that show the box
            ref = typed(view, "from")
            ref = (clean_url(ref) if looks_like_url(ref) else ref.strip(":")) if ref else None
            if ref != p.starter_ref:
                p.starter_ref, p.starter = ref, None

    def _redraw(self, client, key: str, p: Pending, view_id: str) -> None:
        self._delete_file(client, p)
        p.emoji = None
        try:
            self._draw_and_show(client, key, p, view_id)
        except Exception:
            log.exception("AI regenerate :%s: crashed", p.name)
            self._update(client, view_id, error_view(key, p, "something broke, check the bot's logs"), "the error view")

    def on_submit(self, ack, body, client, view):
        key = json.loads(view.get("private_metadata") or "{}").get("key", "")
        p = self._get(key)
        if p is None:
            ack(response_action="errors", errors={"prompt": "This preview expired. Close it and run the command again."})
            return
        if p.emoji is None:  # "Try again" on the error view
            self._take_edits(p, view)
            ack(response_action="update", view=loading_view(key, p, "Redrawing"))
            self._redraw(client, key, p, view["id"])
            return
        prompt = typed(view, "prompt")
        if prompt:
            p.prompt = prompt
        name = normalize_name(view["state"]["values"]["name"]["value"].get("value") or "")
        if not valid_name(name):
            ack(response_action="errors", errors={"name": "Use lowercase letters, numbers, _ and -"})
            return

        # emoji.add is quick, so try it inside Slack's 3 s window: then a taken
        # name can be shown right on the name field for a quick rename.
        result: dict = {}

        def add():
            try:
                self.uploader.add(name, p.emoji)
                result["ok"] = True
            except UploadError as e:
                result["error"] = e
            except Exception as e:
                log.exception("emoji.add crashed")
                result["error"] = e

        t = threading.Thread(target=add, daemon=True)
        t.start()
        t.join(ADD_WAIT)
        if "error" in result:
            ack(response_action="errors", errors={"name": str(result["error"])[:150]})
            return
        ack()  # closes the modal
        if t.is_alive():
            t.join(30)
        hook = WebhookClient(p.response_url)
        if result.get("ok"):
            log.info("added AI emoji :%s: for %s", name, p.user)
            if self.archive:
                self.archive.save(name, p.emoji, p.ctx, "ai", prompt=p.prompt, model=self.generator.model,
                                  source_url=p.starter_ref if p.starter_ref and looks_like_url(p.starter_ref) else None)
            self._forget(client, key)
            if self.public:
                hook.send(text=f"<@{p.user}> added :{name}: `:{name}:` (AI: “{p.prompt}”)", response_type="in_channel")
            else:
                hook.send(text=f"Added :{name}: `:{name}:`", response_type="ephemeral")
        else:
            err = result.get("error") or "Slack took too long to answer, check whether it was added"
            hook.send(text=f":warning: `:{name}:` {err}", response_type="ephemeral")

    def on_closed(self, ack, body, client, view):
        ack()
        key = json.loads(view.get("private_metadata") or "{}").get("key", "")
        self._forget(client, key)
