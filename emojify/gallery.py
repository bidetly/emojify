"""A tiny web gallery of every archived emoji, served from the bot's container.

GET /                 the page (search, filter, click for details)
GET /api/emoji.json   all records, newest first
GET /img/<key>        an archived image (only keys that belong to a record)
GET /healthz          "ok"
GET /favicon.ico, /favicon.png, /apple-touch-icon.png   the bot's avatar (no login needed)

Optional HTTP basic auth with GALLERY_USER / GALLERY_PASSWORD.
"""

from __future__ import annotations

import base64
import hmac
import html
import json
import logging
import threading
from collections import OrderedDict
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

from . import __version__, icons
from .archive import Archive
from .version import git_sha

log = logging.getLogger("emojify.gallery")

CACHE_BYTES = 64 * 1024 * 1024

ICONS = {
    "/favicon.ico": (icons.FAVICON_ICO, "image/x-icon"),
    "/favicon.png": (icons.FAVICON_PNG, "image/png"),
    "/apple-touch-icon.png": (icons.APPLE_TOUCH_ICON_PNG, "image/png"),
}


class ImageCache:
    def __init__(self, max_bytes: int = CACHE_BYTES):
        self.max_bytes = max_bytes
        self._items: OrderedDict[str, tuple[bytes, str]] = OrderedDict()
        self._size = 0
        self._lock = threading.Lock()

    def get(self, key: str):
        with self._lock:
            hit = self._items.get(key)
            if hit:
                self._items.move_to_end(key)
            return hit

    def put(self, key: str, value: tuple[bytes, str]) -> None:
        with self._lock:
            if key in self._items:
                return
            self._items[key] = value
            self._size += len(value[0])
            while self._size > self.max_bytes and self._items:
                _, (data, _) = self._items.popitem(last=False)
                self._size -= len(data)


def make_handler(archive: Archive, user: str = "", password: str = ""):
    cache = ImageCache()
    sha = git_sha()
    label = f"emojify {__version__}" + (f" · {sha[:7]}" if sha != "unknown" else "")
    page = PAGE.replace("{{VERSION}}", html.escape(label)).encode()
    expected = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode() if password else None

    class Handler(BaseHTTPRequestHandler):
        server_version = f"emojify/{__version__}"

        def log_message(self, fmt, *args):  # quiet: only errors go to the log
            pass

        def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _authorized(self) -> bool:
            if not expected:
                return True
            got = self.headers.get("Authorization", "")
            if hmac.compare_digest(got.encode(), expected.encode()):
                return True
            self._send(401, b"login required", "text/plain", {"WWW-Authenticate": 'Basic realm="emojify"'})
            return False

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/healthz":
                return self._send(200, b"ok", "text/plain")
            if path in ICONS:
                body, ctype = ICONS[path]
                return self._send(200, body, ctype, {"Cache-Control": "public, max-age=86400"})
            if not self._authorized():
                return
            try:
                if path in ("/", "/index.html"):
                    return self._send(200, page, "text/html; charset=utf-8",
                                      {"Content-Security-Policy": "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src 'self'"})
                if path == "/api/emoji.json":
                    recs = [asdict(r) for r in reversed(archive.records())]
                    return self._send(200, json.dumps(recs).encode(), "application/json", {"Cache-Control": "no-store"})
                if path.startswith("/img/"):
                    key = unquote(path[5:])
                    hit = cache.get(key)
                    if hit is None:
                        hit = archive.image(key)
                        if hit is None:
                            return self._send(404, b"not found", "text/plain")
                        cache.put(key, hit)
                    return self._send(200, hit[0], hit[1], {"Cache-Control": "public, max-age=31536000, immutable"})
                return self._send(404, b"not found", "text/plain")
            except Exception:
                log.exception("gallery error on %s", path)
                return self._send(500, b"error", "text/plain")

    return Handler


def serve(archive: Archive, port: int = 8080, user: str = "emojify", password: str = "") -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer(("0.0.0.0", port), make_handler(archive, user, password))
    threading.Thread(target=httpd.serve_forever, name="gallery", daemon=True).start()
    log.info("gallery on http://0.0.0.0:%d/%s", port, " (password protected)" if password else "")
    return httpd


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>emojify gallery</title>
<link rel="icon" href="/favicon.ico" sizes="48x48"><link rel="icon" type="image/png" href="/favicon.png"><link rel="apple-touch-icon" href="/apple-touch-icon.png">
<style>
:root{--bg:#16121c;--card:#221b2b;--line:#352a42;--text:#eee8f5;--dim:#a99bb8;--accent:#f5c542;--ai:#b98cff}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%;text-size-adjust:100%}img{max-width:100%}body{margin:0;overflow-x:hidden;background:var(--bg);color:var(--text);font:15px/1.4 system-ui,-apple-system,Segoe UI,sans-serif}
header{position:sticky;top:0;z-index:2;background:var(--bg);border-bottom:1px solid var(--line);padding:14px 20px;display:flex;gap:14px;align-items:center;flex-wrap:wrap}
h1{font-size:20px;margin:0 8px 0 0}h1 span{color:var(--accent)}
input{flex:1;min-width:200px;background:var(--card);border:1px solid var(--line);color:var(--text);border-radius:8px;padding:9px 12px;font-size:16px}
.chips{display:flex;gap:6px}.chip{background:var(--card);border:1px solid var(--line);color:var(--dim);border-radius:999px;padding:6px 12px;cursor:pointer;font-size:13px}
.chip.on{color:var(--bg);background:var(--accent);border-color:var(--accent)}
#count{color:var(--dim);font-size:13px}
main{display:grid;grid-template-columns:repeat(auto-fill,minmax(120px,1fr));gap:12px;padding:20px}
.e{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 8px 8px;text-align:center;cursor:pointer;min-width:0}
.e:hover{border-color:var(--accent)}.e img{width:64px;height:64px;object-fit:contain;image-rendering:auto}
.e .n{font:12px ui-monospace,Menlo,monospace;margin-top:6px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.e .m{font-size:11px;color:var(--dim);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.e .ai{color:var(--ai)}
#empty{color:var(--dim);padding:40px;text-align:center;grid-column:1/-1}
dialog{background:var(--card);color:var(--text);border:1px solid var(--line);border-radius:14px;max-width:520px;width:92vw;padding:22px}
dialog::backdrop{background:#000a}dialog img{display:block;margin:0 auto 14px;width:128px;height:128px;object-fit:contain;background:repeating-conic-gradient(#2c2436 0 25%,#251e2e 0 50%) 0 0/16px 16px;border-radius:8px}
dialog h2{font:18px ui-monospace,Menlo,monospace;text-align:center;margin:0 0 12px}
dl{display:grid;grid-template-columns:auto 1fr;gap:6px 14px;margin:0}dt{color:var(--dim)}dd{margin:0;overflow-wrap:anywhere}
.sizes{display:flex;justify-content:center;align-items:end;gap:14px;margin-bottom:14px}.sizes img{margin:0}
.copy{background:none;border:1px solid var(--line);color:var(--dim);border-radius:6px;cursor:pointer;font-size:13px;padding:3px 8px;margin-left:8px;vertical-align:middle}
.copy:hover{color:var(--text);border-color:var(--accent)}.copy.ok{color:var(--bg);background:var(--accent);border-color:var(--accent)}
.e{position:relative}.e .copy{position:absolute;top:6px;right:6px;margin:0;padding:2px 6px;font-size:12px;opacity:0}.e:hover .copy,.e .copy:focus{opacity:1}
@media (hover:none){.e .copy{opacity:1}}
@media (max-width:480px){header{padding:12px 14px;gap:10px}input{min-width:0;flex-basis:100%;order:3}main{padding:14px;gap:10px}}
footer{color:var(--dim);opacity:.5;font-size:11px;text-align:center;padding:4px 20px 24px}
button.x{float:right;background:none;border:0;color:var(--dim);font-size:22px;cursor:pointer}
</style></head><body>
<header><h1>emojify <span>gallery</span></h1>
<input id="q" type="search" placeholder="Search names, prompts, people, channels…">
<div class="chips"><button class="chip on" data-f="all">All</button><button class="chip" data-f="ai">AI</button><button class="chip" data-f="img">Images</button></div>
<span id="count"></span></header>
<main id="grid"></main>
<footer>{{VERSION}}</footer>
<dialog id="d"></dialog>
<script>
let all=[],filter="all";
const COPY='<svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" style="vertical-align:-1px"><rect x="5" y="5" width="9" height="9" rx="1.5"/><path d="M11 5V3.5A1.5 1.5 0 0 0 9.5 2h-6A1.5 1.5 0 0 0 2 3.5v6A1.5 1.5 0 0 0 3.5 11H5"/></svg>';
const $=s=>document.querySelector(s),esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const img=r=>"/img/"+r.image_key.split("/").map(encodeURIComponent).join("/");
const when=s=>new Date(s).toLocaleString(undefined,{dateStyle:"medium",timeStyle:"short"});
function render(){
  const q=$("#q").value.trim().toLowerCase();
  const rows=all.filter(r=>(filter==="all"||(filter==="ai")===(r.source==="ai"))&&
    (!q||[r.name,r.prompt,r.user_name,r.channel_name].some(v=>(v||"").toLowerCase().includes(q))));
  $("#count").textContent=rows.length+" of "+all.length;
  $("#grid").innerHTML=rows.length?rows.map((r,i)=>`<div class="e" data-i="${all.indexOf(r)}" title="${esc(r.prompt||r.name)}">
    <button class="copy" data-copy=":${esc(r.name)}:" title="Copy :${esc(r.name)}:">${COPY}</button>
    <img loading="lazy" src="${img(r)}" alt=":${esc(r.name)}:"><div class="n">${esc(r.name)}</div>
    <div class="m ${r.source==="ai"?"ai":""}">${r.source==="ai"?"AI · ":""}${esc(r.user_name||"")}</div></div>`).join("")
    :`<div id="empty">${all.length?"Nothing matches.":"No emoji yet. Go /emojify something."}</div>`;
}
function show(r){
  const row=(k,v)=>v?`<dt>${k}</dt><dd>${v}</dd>`:"";
  $("#d").innerHTML=`<button class="x" onclick="d.close()">×</button><h2>${esc(r.name)}<button class="copy" data-copy=":${esc(r.name)}:" title="Copy :${esc(r.name)}:">${COPY} Copy</button></h2>
  <div class="sizes"><img src="${img(r)}" style="width:128px;height:128px"><img src="${img(r)}" style="width:32px;height:32px"><img src="${img(r)}" style="width:22px;height:22px"></div>
  <dl>${row("Prompt",esc(r.prompt))}${row("Model",esc(r.model))}${row("Added by",esc(r.user_name||r.user_id))}
  ${row("Channel",r.channel_name?"#"+esc(r.channel_name):esc(r.channel_id))}${row("When",esc(when(r.created_at)))}
  ${row("Source",esc(r.source))}${row("From",r.source_url?`<a style="color:var(--accent)" href="${esc(r.source_url)}" rel="noreferrer" target="_blank">${esc(r.source_url)}</a>`:"")}
  ${row("Size",`${r.width}×${r.height} ${r.content_type.split("/")[1]}${r.frames>1?`, ${r.frames} frames`:""}, ${(r.bytes/1024).toFixed(1)} KB`)}
  <dt></dt><dd><a style="color:var(--accent)" href="${img(r)}" download="${esc(r.name)}.${r.content_type.split("/")[1]}">Download</a></dd></dl>`;
  $("#d").showModal();
}
// Copy works on plain http too (navigator.clipboard needs https, so fall back to execCommand).
async function copy(text){
  try{if(navigator.clipboard&&window.isSecureContext){await navigator.clipboard.writeText(text);return true}}catch(e){}
  const t=document.createElement("textarea");t.value=text;t.setAttribute("readonly","");t.style.cssText="position:fixed;opacity:0";
  (document.querySelector("dialog[open]")||document.body).appendChild(t);t.select();
  let ok=false;try{ok=document.execCommand("copy")}catch(e){}t.remove();return ok;
}
document.addEventListener("click",async e=>{
  const b=e.target.closest(".copy");if(!b)return;e.stopPropagation();
  const ok=await copy(b.dataset.copy),old=b.innerHTML;
  b.classList.add("ok");b.textContent=ok?"Copied!":"Press ⌘C";
  setTimeout(()=>{b.classList.remove("ok");b.innerHTML=old},1200);
},true);
$("#q").oninput=render;
// Focus search only with a mouse: on phones it pops the keyboard and iOS zooms in on load.
if(matchMedia("(hover:hover) and (pointer:fine)").matches)$("#q").focus();
document.querySelectorAll(".chip").forEach(c=>c.onclick=()=>{document.querySelectorAll(".chip").forEach(x=>x.classList.toggle("on",x===c));filter=c.dataset.f;render()});
$("#grid").onclick=e=>{const el=e.target.closest(".e");if(el)show(all[+el.dataset.i])};
fetch("/api/emoji.json").then(r=>r.json()).then(j=>{all=j;render()});
</script></body></html>
"""
