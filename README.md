# emojify ✨

A Slack bot that turns any image into a custom emoji.

```
/emojify party_parrot https://example.com/parrot.gif         # from a link
/emojify party_parrot                                        # opens a form to upload a file (or paste a link)
/emojify stonks_ape --ai ape in a suit riding a rocket       # AI draws it, you approve it
/emojify stonks_ape --ai                                     # form: prompt + optional starter image (upload, link or emoji)
/emojify pirate_parrot --ai make it a pirate --from party_parrot   # AI remixes an existing emoji
/emojify ape2 --ai cartoon version --from https://example.com/ape.jpg  # ...or any image link
/emojify --gallery                                           # link to the gallery
/emojify --help
```

Or on any message that has an image in it: **⋯ → Emojify image**.

Images are trimmed of empty borders, fitted into 128×128 (padded square with transparency) and saved as PNG. Animated GIF, WebP and APNG stay animated: they're converted to GIF and squeezed under Slack's 128 KB limit by cutting colours, then frames, then size, only as much as needed.

### AI emoji
`/emojify <name> --ai <what to draw>` (the older `<name> ai: <prompt>` still works) asks OpenAI's image API for a picture on a transparent background, shrinks it to emoji size and opens a pop-up window that only you see: the preview (big, and at chat size), an editable name and prompt, **Regenerate** (with your edited prompt), **Add emoji** and **Cancel**. Nothing is added until you press Add; if the name is taken you can rename it right there. Previews live in the bot's memory, so they expire if the bot restarts.

**Starter images:** add `--from <image link or emoji name>` and the AI edits that image instead of drawing from scratch (OpenAI's image edit endpoint). To remix an image someone posted, or one you upload, use **⋯ → Emojify image** on the message (or `/emojify <name>` to upload) and fill in the optional *AI remix* box. The preview window also has a *Start from* box, so you can change the starter before you hit Regenerate. Existing emoji are looked up by name through your Slack session (custom emoji only).

It's optional: without `OPENAI_API_KEY` the bot works as before and says AI isn't set up. Each image costs a cent or two at `low` quality (plenty for 128 px). `EMOJIFY_AI_DAILY_LIMIT` (default 50 a day) caps spend. To get a key: sign up at <https://platform.openai.com>, add a payment method and a few dollars of credit under **Settings → Billing**, then create a key under **API keys**. OpenAI may ask you to verify the organization (**Settings → Organization → General**) before it allows image models.

### Archive and gallery
With `S3_BUCKET` set, every emoji the bot adds is also saved to S3: the exact image Slack got, plus a JSON record next to it (name, who added it, which channel, AI prompt and model if any, source link, size, time). Keys look like `emojify/2026/12/18/20261218T013559Z-party_parrot.gif` / `.json`. Saving is best effort: if S3 is down or the keys are wrong, the emoji is still added and the bot logs why.

The container also serves a gallery on port 8080 (published as `8088` on the host by `compose.yml`; change it with `GALLERY_HOST_PORT`): a searchable grid of every archived emoji, filterable by AI vs images, and click one to see who made it, where, the prompt and a download link. Set `GALLERY_PASSWORD` to require a login (user `emojify`). Records are read from the bucket once at startup and kept in memory. Emoji deleted in Slack stay in the archive.

**IAM:** create an IAM user (e.g. `emojify-bot`) with an access key and only this policy. It can read and write the bucket, nothing else:
```json
{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect": "Allow", "Action": "s3:ListBucket", "Resource": "arn:aws:s3:::emojify-bidetly"},
    {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject"], "Resource": "arn:aws:s3:::emojify-bidetly/*"}
  ]
}
```
The bucket can stay private (Block Public Access on): the gallery fetches images through the bot.

It runs in **Socket Mode** like [stonks](https://github.com/bidetly/stonks): no public URL, no open ports.

## How it adds emoji (read this)

Slack has no public API for adding emoji outside Enterprise Grid (`admin.emoji.add`). So emojify calls `emoji.add`, the endpoint the Slack web app uses when you upload an emoji by hand, with **your own browser session** (an `xoxc-` token and the `d` cookie). That means:

- New emoji show up as added by you.
- It's undocumented. Slack could change or block it without notice.
- The session dies if you sign out of Slack in that browser (or Slack expires it). The bot then answers "session token has expired" and logs it at startup; grab fresh values and redeploy.
- Those two values are as powerful as your Slack login. Keep them only in the `.env`.

Downloads are restricted to public addresses (no `192.168.x.x`, `localhost`, etc.), capped at 25 MB, and the bot token is only ever sent to `files.slack.com`.

## Setup

### 1. Slack app
1. <https://api.slack.com/apps> → **Create New App** → **From a manifest**, pick the workspace, paste [`slack-manifest.yaml`](slack-manifest.yaml).
2. **Basic Information** → **App-Level Tokens** → **Generate Token and Scopes**, add `connections:write`. Copy the `xapp-...` token.
3. **Install App** → install. Copy the **Bot User OAuth Token** (`xoxb-...`).

The bot scopes are `commands`, `files:read` (to read images you upload or share) and `files:write` (to show AI previews; the preview file is shared nowhere and deleted afterwards. The preview has to be in a pop-up window, because only the bot's own token can display a private file). Adding a scope later means clicking **Reinstall** on the Install App page.

### 2. Your session token and cookie
In a desktop browser where you're signed in to the workspace:
1. Open `https://<workspace>.slack.com` (the web app) and open DevTools.
2. **Token:** in the Console, run
   ```js
   JSON.parse(localStorage.localConfig_v2).teams[location.pathname.match(/^\/client\/([A-Z0-9]+)/)[1]].token
   ```
   It starts with `xoxc-`. (Or: Network tab → any `api/` request → Payload → `token`.)
3. **Cookie:** Application (Chrome) / Storage (Firefox) tab → Cookies → `https://app.slack.com` → copy the value of **`d`**. It starts with `xoxd-`. Copy it exactly as shown (URL-encoded is fine).

Tip: use a browser profile you don't sign out of, so the session lasts.

### 3. Run it
```sh
cp .env.example .env    # fill in the four values
docker compose up -d --build
docker compose logs -f  # "emoji will be added as Slack user ..." then "starting emojify in Socket Mode"
```

### With Arcane (git sync)
Same as stonks: GitOps sync on `https://github.com/bidetly/emojify`, branch `main`, compose path `compose.yml`, **directory mode**. Put `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`, `SLACK_USER_TOKEN` and `SLACK_USER_COOKIE` in the project's `.env`, then **Build & Deploy**.

### Without Docker
```sh
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
set -a; . ./.env; set +a
.venv/bin/python -m emojify
```

## Config

| Variable | Default | |
|---|---|---|
| `SLACK_BOT_TOKEN` | required | `xoxb-...` |
| `SLACK_APP_TOKEN` | required | `xapp-...` with `connections:write` |
| `SLACK_USER_TOKEN` | required | `xoxc-...` from your web session |
| `SLACK_USER_COOKIE` | required | the `d` cookie, `xoxd-...` |
| `EMOJIFY_PUBLIC` | `true` | announce new emoji in the channel; `false` = only you see the result |
| `EMOJIFY_ALLOWED_USERS` | empty (anyone) | comma-separated Slack user IDs allowed to add emoji |
| `OPENAI_API_KEY` | empty (AI off) | turns on `/emojify <name> --ai ...` |
| `OPENAI_IMAGE_MODEL` | `gpt-image-2.6-flare` | any OpenAI image model |
| `OPENAI_IMAGE_QUALITY` | `low` | `low`, `medium` or `high` |
| `EMOJIFY_AI_DAILY_LIMIT` | `50` | AI images per day (0 = no limit) |
| `S3_BUCKET` | empty (off) | turns on the archive and gallery |
| `AWS_REGION` | `us-west-2` | the bucket's region |
| `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` | | the IAM user's key |
| `S3_PREFIX` | `emojify/` | folder inside the bucket |
| `GALLERY_PASSWORD` | empty (open) | basic-auth password, user `emojify` |
| `GALLERY_URL` | empty | what `/emojify --gallery` replies with, e.g. `http://<nas>:8088` |
| `GALLERY_HOST_PORT` | `8088` | host port for the gallery (compose only) |
| `SLACK_WORKSPACE_URL` | looked up | e.g. `https://yourteam.slack.com/` |
| `EMOJIFY_COMMAND` | `/emojify` | if you rename the slash command |
| `LOG_LEVEL` | `INFO` | |

Errors (name taken, bad image, expired session) are always shown only to the person who ran the command.

## Tests
```sh
.venv/bin/pytest
```

## Layout
- `emojify/app.py`: Bolt app: slash command, message shortcut, upload modal, Socket Mode entrypoint
- `emojify/image.py`: trimming, resizing and GIF squeezing (Pillow)
- `emojify/fetch.py`: safe downloads (private-address block, redirect checks, size cap)
- `emojify/cli.py`: parses `/emojify` arguments (`--ai`, `--from`, `--gallery`, `--help`)
- `emojify/genai.py`: OpenAI image API client (falls back to cutting out a plain background if a model can't do transparency)
- `emojify/ai.py`: the AI preview flow and its buttons
- `emojify/archive.py`: S3 copies and JSON records
- `emojify/gallery.py`: the web gallery (stdlib HTTP server, one page)
- `emojify/uploader.py`: the `emoji.add` call and Slack's error codes

## Versioning
The version lives in `emojify/__init__.py` (semver). At startup the bot logs it with the git commit it was built from, e.g. `emojify v1.0.0 (commit 34f73bb8456f)`. `/emojify help` shows the version too.
