"""Slack app: /emojify <name> [url] over Socket Mode."""

from __future__ import annotations

import json
import logging
import os
import sys
import time

from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from slack_sdk.webhook import WebhookClient

from . import __version__
from .archive import Archive, Context
from .fetch import FetchError, Fetcher, clean_url, looks_like_url
from . import ai, gallery
from .genai import DEFAULT_MODEL, ImageGenerator
from .image import ImageError, make_emoji
from .uploader import EmojiUploader, UploadError, normalize_name, valid_name
from .version import git_sha

log = logging.getLogger("emojify")

MODAL_CALLBACK = "emojify_modal"
SHORTCUT_CALLBACK = "emojify_message"
IMAGE_TYPES = ["png", "jpg", "jpeg", "gif", "webp"]

HELP_TEXT = (
    "*Usage:*\n"
    "• `/emojify <name> <image url>` adds the image as `:name:`\n"
    "• `/emojify <name>` opens a form where you can upload a file\n"
    "• `/emojify <name> ai: <what to draw>` has AI draw it; you approve it in a private preview\n"
    "• On any message with an image: *⋯ → Emojify image*\n"
    "Images are trimmed and resized to 128×128, GIFs stay animated.\n"
    f"_emojify v{__version__}_"
)


class Emojifier:
    """The actual work: download, convert, upload. Kept apart from Slack plumbing for tests."""

    def __init__(self, fetcher: Fetcher, uploader: EmojiUploader, archive: Archive | None = None):
        self.fetcher = fetcher
        self.uploader = uploader
        self.archive = archive

    def run(self, name: str, url: str, ctx: Context | None = None, source: str = "url") -> str:
        """Returns a short description of what was added. Raises on failure."""
        t0 = time.monotonic()
        data, _ = self.fetcher.get(url)
        emoji = make_emoji(data, name)
        self.uploader.add(name, emoji)
        if self.archive:
            self.archive.save(name, emoji, ctx or Context(), source, source_url=url)
        kind = f"animated, {emoji.frames} frames" if emoji.animated else "png"
        log.info(
            "added :%s: (%s, %dx%d, %.1f KB) in %.1fs",
            name, kind, emoji.width, emoji.height, len(emoji.data) / 1024, time.monotonic() - t0,
        )
        return f"{emoji.width}×{emoji.height} {kind}, {len(emoji.data) / 1024:.0f} KB"


def parse_command(text: str) -> tuple[str, str | None]:
    """'Party Parrot https://x/y.gif' -> ('party_parrot', 'https://x/y.gif')."""
    words = (text or "").split()
    url = None
    rest = []
    for w in words:
        if url is None and looks_like_url(w):
            url = clean_url(w)
        else:
            rest.append(w)
    return normalize_name("_".join(rest)), url


def error_text(e: Exception) -> str:
    return f":warning: {e}"


def modal_view(name: str = "", metadata: dict | None = None, source_label: str | None = None) -> dict:
    blocks: list[dict] = [
        {
            "type": "input",
            "block_id": "name",
            "label": {"type": "plain_text", "text": "Emoji name"},
            "element": {
                "type": "plain_text_input",
                "action_id": "value",
                "initial_value": name,
                "placeholder": {"type": "plain_text", "text": "party_parrot"},
                "max_length": 100,
            },
            "hint": {"type": "plain_text", "text": "Lowercase letters, numbers, _ and -"},
        }
    ]
    if source_label:
        blocks.append(
            {"type": "context", "elements": [{"type": "mrkdwn", "text": f"Image: {source_label}"}]}
        )
    else:
        blocks += [
            {
                "type": "input",
                "block_id": "file",
                "optional": True,
                "label": {"type": "plain_text", "text": "Upload an image"},
                "element": {
                    "type": "file_input",
                    "action_id": "value",
                    "filetypes": IMAGE_TYPES,
                    "max_files": 1,
                },
            },
            {
                "type": "input",
                "block_id": "url",
                "optional": True,
                "label": {"type": "plain_text", "text": "…or paste an image link"},
                "element": {
                    "type": "url_text_input",
                    "action_id": "value",
                    "placeholder": {"type": "plain_text", "text": "https://…/cat.gif"},
                },
            },
        ]
    return {
        "type": "modal",
        "callback_id": MODAL_CALLBACK,
        "title": {"type": "plain_text", "text": "Emojify"},
        "submit": {"type": "plain_text", "text": "Add emoji"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "private_metadata": json.dumps(metadata or {}),
        "blocks": blocks,
    }


def image_from_message(message: dict) -> tuple[str, str] | None:
    """(url, label) for the first image in a message: a file, an unfurl, or a bare link."""
    for f in message.get("files") or []:
        if (f.get("mimetype") or "").startswith("image/"):
            url = f.get("url_private_download") or f.get("url_private")
            if url:
                return url, f"`{f.get('name') or 'attached file'}`"
    for a in message.get("attachments") or []:
        url = a.get("image_url") or a.get("thumb_url")
        if url:
            return url, f"<{url}|linked image>"
    for b in message.get("blocks") or []:
        if b.get("type") == "image" and b.get("image_url"):
            return b["image_url"], f"<{b['image_url']}|image>"
    for w in (message.get("text") or "").split():
        if looks_like_url(w):
            url = clean_url(w)
            return url, f"<{url}|linked image>"
    return None


def guess_name(label: str) -> str:
    """Suggest an emoji name from a file name like `Party Parrot.gif`."""
    if not label.startswith("`"):
        return ""
    base = label.strip("`").rsplit("/", 1)[-1].rsplit(".", 1)[0]
    name = normalize_name(base)
    return "" if name == "attached_file" else name


def create_app(emojifier: Emojifier, command: str = "/emojify", public: bool = True,
               allowed_users: set[str] | None = None, token: str | None = None,
               generator: ImageGenerator | None = None, ai_daily_limit: int = 50) -> App:
    app = App(token=token or os.environ["SLACK_BOT_TOKEN"])
    ai_flow = (ai.register(app, generator, emojifier.uploader, public, ai_daily_limit, archive=emojifier.archive)
               if generator else None)

    def allowed(user_id: str) -> bool:
        return not allowed_users or user_id in allowed_users

    def finish(respond_url: str, ctx: Context, name: str, url: str, source: str) -> None:
        user_id = ctx.user_id
        hook = WebhookClient(respond_url)
        try:
            detail = emojifier.run(name, url, ctx, source)
        except (FetchError, ImageError, UploadError) as e:
            log.info("emojify :%s: failed: %s", name, e)
            hook.send(text=error_text(e), response_type="ephemeral", replace_original=False)
            return
        except Exception:  # never leave the user hanging
            log.exception("emojify :%s: crashed", name)
            hook.send(text=":warning: something broke, check the bot's logs", response_type="ephemeral")
            return
        if public:
            hook.send(text=f"<@{user_id}> added :{name}: `:{name}:`", response_type="in_channel",
                      replace_original=False)
        else:
            hook.send(text=f"Added :{name}: `:{name}:` ({detail})", response_type="ephemeral",
                      replace_original=False)

    @app.command(command)
    def emojify(ack, command, client, respond):
        user = command["user_id"]
        text = (command.get("text") or "").strip()
        if text.lower() in ("", "help", "?"):
            ack(text=HELP_TEXT)
            return
        if not allowed(user):
            ack(text=":no_entry: you're not on this bot's list of emoji makers")
            return
        ai_request = ai.parse_ai(text)
        if ai_request:
            name, prompt = normalize_name(ai_request[0]), ai_request[1]
            if ai_flow is None:
                ack(text=":warning: AI emoji aren't set up (the bot needs an `OPENAI_API_KEY`)")
            elif not valid_name(name) or not prompt:
                ack(text=":warning: usage: `/emojify <name> ai: <what to draw>`")
            else:
                ack()
                ai_flow.start(client, command["trigger_id"], command["response_url"], user, name, prompt,
                              Context.from_command(command))
            return
        name, url = parse_command(text)
        if url is None:
            ack()
            client.views_open(
                trigger_id=command["trigger_id"],
                view=modal_view(name, {"response_url": command["response_url"],
                                       "ctx": Context.from_command(command).to_dict()}),
            )
            return
        if not valid_name(name):
            ack(text=":warning: give it a name first: `/emojify <name> <image url>`")
            return
        ack(text=f":hourglass_flowing_sand: emojifying `:{name}:`…")
        finish(command["response_url"], Context.from_command(command), name, url, "url")

    @app.shortcut(SHORTCUT_CALLBACK)
    def emojify_message(ack, shortcut, client):
        ack()
        user = shortcut["user"]["id"]
        hook = WebhookClient(shortcut["response_url"])
        if not allowed(user):
            hook.send(text=":no_entry: you're not on this bot's list of emoji makers", response_type="ephemeral")
            return
        found = image_from_message(shortcut.get("message") or {})
        if not found:
            hook.send(text=":warning: I couldn't find an image in that message", response_type="ephemeral")
            return
        url, label = found
        client.views_open(
            trigger_id=shortcut["trigger_id"],
            view=modal_view(guess_name(label), {"response_url": shortcut["response_url"], "url": url,
                                                "ctx": Context.from_payload(shortcut).to_dict()}, label),
        )

    @app.view(MODAL_CALLBACK)
    def modal_submit(ack, body, view):
        user = body["user"]["id"]
        meta = json.loads(view.get("private_metadata") or "{}")
        values = view["state"]["values"]
        name = normalize_name(values["name"]["value"].get("value") or "")
        if not valid_name(name):
            ack(response_action="errors", errors={"name": "Use lowercase letters, numbers, _ and -"})
            return
        url = meta.get("url")
        source = "message" if url else "upload"
        if not url:
            files = (values.get("file") or {}).get("value", {}).get("files") or []
            link = (values.get("url") or {}).get("value", {}).get("value")
            if files:
                url = files[0].get("url_private_download") or files[0].get("url_private")
            elif link:
                url, source = link, "url"
            else:
                ack(response_action="errors", errors={"file": "Upload an image or paste a link below"})
                return
        if not allowed(user):
            ack(response_action="errors", errors={"name": "You're not on this bot's list of emoji makers"})
            return
        ack()
        ctx = Context.from_dict(meta.get("ctx"))
        ctx.user_id = ctx.user_id or user
        finish(meta["response_url"], ctx, name, url, source)

    return app


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    log.info("emojify v%s (commit %s)", __version__, git_sha())
    required = ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_USER_TOKEN", "SLACK_USER_COOKIE")
    missing = [k for k in required if not os.environ.get(k)]
    if missing:
        log.error("missing environment variables: %s", ", ".join(missing))
        sys.exit(f"missing environment variables: {', '.join(missing)}")

    bot_token = os.environ["SLACK_BOT_TOKEN"]
    public = os.environ.get("EMOJIFY_PUBLIC", "true").lower() not in ("0", "false", "no")
    allowed_users = {u.strip() for u in os.environ.get("EMOJIFY_ALLOWED_USERS", "").split(",") if u.strip()}

    try:
        team = WebClient(token=bot_token).auth_test()
    except SlackApiError as e:
        log.error("SLACK_BOT_TOKEN was rejected: %s", e.response.get("error"))
        sys.exit("SLACK_BOT_TOKEN was rejected")
    except Exception as e:  # network down etc.; Docker restarts us
        log.error("couldn't reach Slack: %s", e)
        sys.exit("couldn't reach Slack")
    workspace_url = os.environ.get("SLACK_WORKSPACE_URL") or team["url"]
    log.info("workspace %s (%s)", team.get("team"), workspace_url)

    uploader = EmojiUploader(workspace_url, os.environ["SLACK_USER_TOKEN"], os.environ["SLACK_USER_COOKIE"])
    try:
        who = uploader.whoami()
        log.info("emoji will be added as Slack user %s (%s)", who.get("user"), who.get("user_id"))
    except UploadError as e:
        # Keep running: the command will explain the problem to whoever uses it.
        log.error("session token check failed: %s", e)

    archive = None
    if os.environ.get("S3_BUCKET"):
        archive = Archive(os.environ["S3_BUCKET"], prefix=os.environ.get("S3_PREFIX", "emojify/"),
                          region=os.environ.get("AWS_REGION") or None, version=__version__)
        try:
            log.info("archive s3://%s/%s: %d emoji so far", archive.bucket, archive.prefix, archive.load())
        except Exception as e:  # bad keys/policy: keep the bot up, say why
            log.error("couldn't read the S3 archive (check the IAM policy and keys): %s", e)
        port = int(os.environ.get("GALLERY_PORT") or 8080)
        if port:
            gallery.serve(archive, port, os.environ.get("GALLERY_USER", "emojify"),
                          os.environ.get("GALLERY_PASSWORD", ""))
    else:
        log.info("emoji archive and gallery off (no S3_BUCKET)")
    emojifier = Emojifier(Fetcher(bot_token=bot_token), uploader, archive)
    generator = None
    if os.environ.get("OPENAI_API_KEY"):
        model = os.environ.get("OPENAI_IMAGE_MODEL") or DEFAULT_MODEL
        quality = os.environ.get("OPENAI_IMAGE_QUALITY") or "low"
        generator = ImageGenerator(os.environ["OPENAI_API_KEY"], model=model, quality=quality)
        log.info("AI emoji enabled (%s, %s quality)", model, quality)
    else:
        log.info("AI emoji disabled (no OPENAI_API_KEY)")
    app = create_app(
        emojifier,
        command=os.environ.get("EMOJIFY_COMMAND", "/emojify"),
        public=public,
        allowed_users=allowed_users or None,
        token=bot_token,
        generator=generator,
        ai_daily_limit=int(os.environ.get("EMOJIFY_AI_DAILY_LIMIT") or 50),
    )
    log.info("starting emojify in Socket Mode ✨")
    SocketModeHandler(app, os.environ["SLACK_APP_TOKEN"]).start()


if __name__ == "__main__":
    main()
