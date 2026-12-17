# emojify ✨

A Slack bot that turns any image into a custom emoji.

```
/emojify party_parrot https://example.com/parrot.gif   # from a link
/emojify party_parrot                                  # opens a form to upload a file (or paste a link)
/emojify                                               # help
```

Or on any message that has an image in it: **⋯ → Emojify image**.

Images are trimmed of empty borders, fitted into 128×128 (padded square with transparency) and saved as PNG. Animated GIF, WebP and APNG stay animated: they're converted to GIF and squeezed under Slack's 128 KB limit by cutting colours, then frames, then size, only as much as needed.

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
- `emojify/uploader.py`: the `emoji.add` call and Slack's error codes

## Versioning
The version lives in `emojify/__init__.py` (semver). At startup the bot logs it with the git commit it was built from, e.g. `emojify v1.0.0 (commit 34f73bb8456f)`. `/emojify help` shows the version too.
