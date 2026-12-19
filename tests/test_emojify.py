import io
import json

import httpx
import pytest
from PIL import Image, ImageDraw

from emojify.app import Emojifier, guess_name, help_text, image_from_message, modal_view
from emojify import cli
from emojify.fetch import FetchError, Fetcher, clean_url
from emojify.image import MAX_BYTES, ImageError, make_emoji
from emojify.uploader import EmojiUploader, UploadError, normalize_name, valid_name


def png_bytes(w=400, h=200, color=(255, 0, 0, 255), border=0):
    img = Image.new("RGBA", (w + 2 * border, h + 2 * border), (0, 0, 0, 0))
    ImageDraw.Draw(img).rectangle([border, border, border + w - 1, border + h - 1], fill=color)
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def gif_bytes(frames=30, size=300, noisy=False):
    import random

    rnd = random.Random(1)
    imgs = []
    for i in range(frames):
        im = Image.new("RGB", (size, size), (i * 8 % 255, 40, 200))
        d = ImageDraw.Draw(im)
        d.ellipse([i * 5, i * 5, i * 5 + 80, i * 5 + 80], fill=(255, 255, 0))
        if noisy:
            for _ in range(3000):
                d.point((rnd.randrange(size), rnd.randrange(size)), fill=tuple(rnd.randrange(256) for _ in range(3)))
        imgs.append(im)
    out = io.BytesIO()
    imgs[0].save(out, "GIF", save_all=True, append_images=imgs[1:], duration=50, loop=0)
    return out.getvalue()


# --- image ---------------------------------------------------------------

def test_static_is_square_png_and_trimmed():
    e = make_emoji(png_bytes(400, 200, border=100), "wide")
    assert e.mimetype == "image/png" and e.filename == "wide.png"
    img = Image.open(io.BytesIO(e.data))
    assert img.size == (128, 128)
    # Border was trimmed, so the red bar spans the full width.
    assert img.getpixel((0, 64))[3] == 255 and img.getpixel((127, 64))[3] == 255
    # And it's padded (transparent) top and bottom.
    assert img.getpixel((64, 0))[3] == 0


def test_jpeg_input():
    out = io.BytesIO()
    Image.new("RGB", (1000, 1000), (0, 128, 0)).save(out, "JPEG")
    e = make_emoji(out.getvalue(), "j")
    assert e.mimetype == "image/png" and len(e.data) <= MAX_BYTES


def test_tiny_pixel_art_is_upscaled_crisply():
    e = make_emoji(png_bytes(16, 16), "px")
    assert Image.open(io.BytesIO(e.data)).size == (128, 128)


def test_gif_stays_animated():
    e = make_emoji(gif_bytes(), "anim")
    assert e.mimetype == "image/gif" and e.animated and len(e.data) <= MAX_BYTES
    img = Image.open(io.BytesIO(e.data))
    assert img.size == (128, 128) and img.n_frames == e.frames
    assert img.info.get("loop") == 0


def test_big_gif_is_squeezed_under_limit():
    e = make_emoji(gif_bytes(frames=120, size=400, noisy=True), "big")
    assert len(e.data) <= MAX_BYTES


def test_transparent_gif_keeps_transparency():
    frames = []
    for i in range(4):
        im = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
        ImageDraw.Draw(im).rectangle([10 + i * 10, 10, 50 + i * 10, 50], fill=(0, 0, 255, 255))
        frames.append(im)
    out = io.BytesIO()
    frames[0].save(out, "GIF", save_all=True, append_images=frames[1:], duration=100, loop=0, disposal=2)
    e = make_emoji(out.getvalue(), "t")
    img = Image.open(io.BytesIO(e.data)).convert("RGBA")
    assert img.getpixel((0, 0))[3] == 0


def test_garbage_is_rejected():
    with pytest.raises(ImageError):
        make_emoji(b"<html>nope</html>", "x")


# --- names & parsing -----------------------------------------------------

def test_names():
    assert normalize_name(":Party Parrot:") == "party_parrot"
    assert normalize_name("this-is_fine!!") == "this-is_fine"
    assert valid_name("ok_1-2") and not valid_name("") and not valid_name("Nope")


def test_parse_plain():
    a = cli.parse("party parrot https://x.io/p.gif")
    assert (a.name, a.url, a.ai) == ("party_parrot", "https://x.io/p.gif", None)
    assert cli.parse("<https://x.io/p.gif> doge").name == "doge"
    assert cli.parse("doge").url is None
    assert clean_url("<https://a.b/c.png|c.png>") == "https://a.b/c.png"


def test_parse_flags():
    a = cli.parse("stonks ape --ai ape in a suit riding a rocket")
    assert (a.name, a.ai, a.starter) == ("stonks_ape", "ape in a suit riding a rocket", None)
    a = cli.parse("pirate_parrot --ai make it a pirate --from :party_parrot:")
    assert (a.ai, a.starter) == ("make it a pirate", "party_parrot")
    a = cli.parse("x --from https://e.com/a.png --ai cartoon")
    assert (a.ai, a.starter) == ("cartoon", "https://e.com/a.png")
    a = cli.parse("x https://e.com/a.png --ai cartoon")  # link + --ai means "start from this"
    assert (a.url, a.starter) == (None, "https://e.com/a.png")
    assert cli.parse("doge —ai em dash from macOS").ai == "em dash from macOS"
    assert cli.parse("diamond hands ai: ape").ai == "ape"  # old form still works
    assert cli.parse("--gallery").gallery and cli.parse("--help").help and cli.parse("").help
    assert cli.parse("-h").help and cli.parse("help").help
    assert cli.parse("doge --ai").ai == ""  # opens the AI form
    for bad in ("doge --ai x --from",):
        with pytest.raises(cli.UsageError):
            cli.parse(bad)


def test_help_text():
    t = help_text(ai_on=True, gallery_url="http://g")
    assert "--ai" in t and "--from" in t and "--gallery" in t
    t = help_text(ai_on=False, gallery_url=None)
    assert "--ai" not in t and "--gallery" not in t and "--help" in t


def test_image_from_message():
    msg = {"files": [{"mimetype": "application/pdf", "url_private": "x"},
                     {"mimetype": "image/gif", "name": "Party Parrot.gif",
                      "url_private_download": "https://files.slack.com/a/pp.gif"}]}
    url, label = image_from_message(msg)
    assert url == "https://files.slack.com/a/pp.gif" and guess_name(label) == "party_parrot"
    assert image_from_message({"text": "look <https://i.imgur.com/x.png>"})[0] == "https://i.imgur.com/x.png"
    assert image_from_message({"text": "nothing here"}) is None


def test_modal_view_roundtrips_metadata():
    v = modal_view("doge", {"response_url": "https://hooks"}, None)
    assert json.loads(v["private_metadata"]) == {"response_url": "https://hooks"}
    assert {b["block_id"] for b in v["blocks"] if "block_id" in b} == {"name", "file", "url"}


# --- fetch ---------------------------------------------------------------

def test_fetch_blocks_private_addresses():
    f = Fetcher()
    for url in ("http://127.0.0.1/x.png", "http://192.168.1.10:3552/", "http://localhost/x", "file:///etc/passwd"):
        with pytest.raises(FetchError):
            f.get(url)


def test_fetch_follows_redirects_and_only_sends_token_to_slack():
    seen = []

    def handler(req: httpx.Request):
        seen.append((req.url.host, req.headers.get("authorization")))
        if req.url.host == "files.slack.com":
            return httpx.Response(302, headers={"location": "https://cdn.example.com/a.png"})
        return httpx.Response(200, content=b"PNGDATA", headers={"content-type": "image/png"})

    f = Fetcher(bot_token="xoxb-1", client=httpx.Client(transport=httpx.MockTransport(handler)), check_hosts=False)
    assert f.get("https://files.slack.com/files-pri/T/a.png") == (b"PNGDATA", "image/png")
    assert seen == [("files.slack.com", "Bearer xoxb-1"), ("cdn.example.com", None)]


# --- uploader ------------------------------------------------------------

def make_uploader(reply):
    calls = []

    def handler(req: httpx.Request):
        calls.append(req)
        return httpx.Response(200, json=reply)

    client = httpx.Client(transport=httpx.MockTransport(handler), headers={"Cookie": "d=xoxd-abc"})
    return EmojiUploader("https://team.slack.com/", "xoxc-1", "d=xoxd-abc", client=client), calls


def test_upload_ok_sends_multipart():
    up, calls = make_uploader({"ok": True})
    up.add("doge", make_emoji(png_bytes(), "doge"))
    req = calls[0]
    assert str(req.url) == "https://team.slack.com/api/emoji.add"
    body = req.read()
    assert b'name="mode"' in body and b"data" in body and b'name="token"' in body and b"xoxc-1" in body
    assert b'filename="doge.png"' in body
    assert req.headers["cookie"] == "d=xoxd-abc"


def test_upload_name_taken():
    up, _ = make_uploader({"ok": False, "error": "error_name_taken"})
    with pytest.raises(UploadError, match="already an emoji called `:doge:`"):
        up.add("doge", make_emoji(png_bytes(), "doge"))


def test_emojifier_end_to_end():
    png = png_bytes()
    fetcher = Fetcher(client=httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, content=png, headers={"content-type": "image/png"}))), check_hosts=False)
    up, calls = make_uploader({"ok": True})
    assert "128×128 png" in Emojifier(fetcher, up).run("doge", "https://example.com/doge.png")
    assert len(calls) == 1


# --- AI ------------------------------------------------------------------

import base64

from emojify.ai import DailyLimit, Pending, preview_view
from emojify.genai import GenerateError, ImageGenerator, remove_background


def test_daily_limit():
    lim = DailyLimit(2)
    assert lim.take() and lim.take() and not lim.take()
    assert all(DailyLimit(0).take() for _ in range(5))


def test_preview_view_has_image_name_and_regen():
    p = Pending("doge", "a dog", "U1", "https://hooks", make_emoji(png_bytes(), "doge"), file_id="F123")
    v = preview_view("k1", p)
    assert v["submit"]["text"] == "Add emoji" and json.loads(v["private_metadata"]) == {"key": "k1"}
    assert any(b.get("slack_file") == {"id": "F123"} for b in v["blocks"])
    assert v["blocks"][0]["element"]["initial_value"] == "doge"
    actions = next(b for b in v["blocks"] if b["type"] == "actions")["elements"]
    assert [a["action_id"] for a in actions] == ["emojify_ai_regen"]


def _openai(handler):
    return ImageGenerator("sk-test", client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_generate_transparent():
    png = png_bytes()
    seen = []

    def handler(req):
        seen.append(json.loads(req.content))
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png).decode()}]})

    assert _openai(handler).generate("a dog") == png
    assert seen[0]["background"] == "transparent" and "a dog" in seen[0]["prompt"]


def test_generate_falls_back_when_transparency_unsupported():
    solid = io.BytesIO()
    im = Image.new("RGB", (200, 200), "white")
    ImageDraw.Draw(im).ellipse([50, 50, 150, 150], fill="red")
    im.save(solid, "PNG")
    calls = []

    def handler(req):
        body = json.loads(req.content)
        calls.append(body)
        if "background" in body:
            return httpx.Response(400, json={"error": {"message": "background 'transparent' is not supported"}})
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(solid.getvalue()).decode()}]})

    out = Image.open(io.BytesIO(_openai(handler).generate("a ball")))
    assert len(calls) == 2 and out.getpixel((0, 0))[3] == 0 and out.getpixel((100, 100))[3] == 255


def test_generate_errors_are_friendly():
    gen = _openai(lambda r: httpx.Response(400, json={"error": {"code": "moderation_blocked", "message": "no"}}))
    with pytest.raises(GenerateError, match="safety filter"):
        gen.generate("x")
    gen = _openai(lambda r: httpx.Response(401, json={"error": {"message": "bad key"}}))
    with pytest.raises(GenerateError, match="API key"):
        gen.generate("x")


def test_preview_without_image_says_why():
    p = Pending("doge", "a dog", "U1", "https://hooks", make_emoji(png_bytes(), "doge"), preview_error="missing `files:write`")
    texts = json.dumps(preview_view("k", p))
    assert "No preview: missing `files:write`" in texts and "slack_file" not in texts


def test_prompt_is_editable_in_preview_and_error_views():
    from emojify.ai import error_view, typed

    p = Pending("doge", "a dog", "U1", "https://hooks", make_emoji(png_bytes(), "doge"), file_id="F1")
    for v in (preview_view("k", p), error_view("k", p, "nope")):
        prompt = next(b for b in v["blocks"] if b.get("block_id") == "prompt")
        assert prompt["element"]["initial_value"] == "a dog" and prompt["element"]["multiline"]
        assert "submit" in v  # input blocks need a submit button
    assert typed({"state": {"values": {"prompt": {"value": {"value": " a cat "}}}}}, "prompt") == "a cat"
    assert typed({}, "prompt") is None


def test_loading_view_shows_prompt_verbatim():
    from emojify.ai import loading_view

    p = Pending("wow-dungeon", "world of warcraft dungeon", "U1", "https://hooks")
    texts = [b["text"]["text"] for b in loading_view("k", p)["blocks"] if b["type"] == "section"]
    assert "world of warcraft dungeon" in texts and not any("*" in t or "_" in t.replace(":wow-dungeon:", "") for t in texts)


# --- archive & gallery ------------------------------------------------------

import threading
import urllib.request

from emojify.archive import Archive, Context
from emojify.gallery import serve


class FakeS3:
    def __init__(self):
        self.objects = {}

    def put_object(self, Bucket, Key, Body, ContentType, **kw):
        self.objects[Key] = (Body, ContentType)

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Key][0])}

    def get_paginator(self, _):
        s3 = self

        class P:
            def paginate(self, Bucket, Prefix):
                yield {"Contents": [{"Key": k} for k in sorted(s3.objects) if k.startswith(Prefix)]}

        return P()


def test_archive_saves_image_and_record_and_reloads():
    s3 = FakeS3()
    a = Archive("b", client=s3, version="9.9")
    ctx = Context("U1", "joe", "C1", "stonks")
    rec = a.save("ape", make_emoji(png_bytes(), "ape"), ctx, "ai", prompt="an ape", model="m",
                 source_url="https://files.slack.com/x")
    assert rec.image_key.startswith("emojify/") and rec.image_key.endswith("-ape.png")
    meta = json.loads(s3.objects[rec.image_key[:-4] + ".json"][0])
    assert meta["channel_name"] == "stonks" and meta["prompt"] == "an ape" and meta["source_url"] is None
    b = Archive("b", client=s3)
    assert b.load() == 1 and b.records()[0].user_name == "joe"
    assert b.image(rec.image_key)[1] == "image/png" and b.image("emojify/other.png") is None


def test_archive_failure_does_not_raise():
    class Broken(FakeS3):
        def put_object(self, **kw):
            raise RuntimeError("AccessDenied")

    assert Archive("b", client=Broken()).save("x", make_emoji(png_bytes(), "x"), Context(), "url") is None


def test_gallery_serves_page_json_images_and_auth():
    s3 = FakeS3()
    a = Archive("b", client=s3)
    rec = a.save("doge", make_emoji(png_bytes(), "doge"), Context(user_name="joe"), "url")
    httpd = serve(a, port=0, password="pw")
    port = httpd.server_address[1]
    base = f"http://127.0.0.1:{port}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with pytest.raises(urllib.error.HTTPError) as e:
            opener.open(base + "/")
        assert e.value.code == 401
        auth = {"Authorization": "Basic " + base64.b64encode(b"emojify:pw").decode()}
        get = lambda p: opener.open(urllib.request.Request(base + p, headers=auth))
        assert b"emojify" in get("/").read()
        assert json.loads(get("/api/emoji.json").read())[0]["name"] == "doge"
        r = get("/img/" + rec.image_key)
        assert r.headers["Content-Type"] == "image/png"
        assert opener.open(base + "/healthz").read() == b"ok"
        assert b'rel="icon"' in get("/").read()
        for icon, ctype in [("/favicon.ico", "image/x-icon"), ("/favicon.png", "image/png"),
                            ("/apple-touch-icon.png", "image/png")]:
            r = opener.open(base + icon)  # no login needed
            assert r.headers["Content-Type"] == ctype and len(r.read()) > 100
    finally:
        httpd.shutdown()


def test_generate_with_starter_uses_edit_endpoint():
    png = png_bytes()
    seen = []

    def handler(req):
        seen.append((str(req.url), json.loads(req.content)))
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png).decode()}]})

    _openai(handler).generate("make it a pirate", starter=gif_bytes(frames=3))
    url, body = seen[0]
    assert url.endswith("/v1/images/edits") and "Turn the attached image" in body["prompt"]
    assert body["images"][0]["image_url"].startswith("data:image/png;base64,")


def test_emoji_url_follows_aliases():
    up, _ = make_uploader({"ok": True, "emoji": {"pp": "alias:party_parrot", "party_parrot": "https://emoji.slack-edge.com/T/pp.gif"}})
    assert up.emoji_url("pp") == "https://emoji.slack-edge.com/T/pp.gif"
    with pytest.raises(UploadError, match="no custom emoji"):
        up.emoji_url("thumbsup")
