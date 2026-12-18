"""Parse `/emojify` arguments, command-line style.

    /emojify <name> [image url]
    /emojify <name> --ai <what to draw> [--from <image url | existing emoji>]
    /emojify --gallery
    /emojify --help

The older `/emojify <name> ai: <prompt>` form still works.
"""

from __future__ import annotations

from dataclasses import dataclass

from .fetch import clean_url, looks_like_url
from .uploader import normalize_name

FLAGS_WITH_VALUE = {"--ai", "--from"}
FLAGS = FLAGS_WITH_VALUE | {"--gallery", "--help", "-h"}


class UsageError(Exception):
    pass


@dataclass
class Args:
    name: str = ""
    url: str | None = None
    ai: str | None = None  # the prompt, when --ai was given
    starter: str | None = None  # --from: an image link or an existing emoji name
    gallery: bool = False
    help: bool = False


def _flag(word: str) -> str | None:
    w = word.lower().replace("—", "--").replace("–", "--")  # Slack/macOS may turn -- into a dash
    if w in FLAGS:
        return w
    if w.startswith("--ai:"):  # "--ai:" sloppy form
        return "--ai"
    return None


def parse(text: str) -> Args:
    text = (text or "").strip()
    # Legacy "name ai: prompt"
    i = text.lower().find(" ai:")
    if i > 0 and "--ai" not in text.lower():
        text = text[:i] + " --ai " + text[i + 4:]

    a = Args()
    words = text.split()
    if not words or words[0].lower() in ("help", "?"):
        a.help = True
        return a

    name_words: list[str] = []
    ai_words: list[str] | None = None
    k = 0
    while k < len(words):
        w = words[k]
        flag = _flag(w)
        if flag in ("--help", "-h"):
            a.help = True
        elif flag == "--gallery":
            a.gallery = True
        elif flag == "--from":
            if k + 1 >= len(words) or _flag(words[k + 1]):
                raise UsageError("`--from` needs an image link or an emoji name")
            k += 1
            a.starter = clean_url(words[k]) if looks_like_url(words[k]) else words[k].strip(":")
        elif flag == "--ai":
            ai_words = []
            rest = w[5:] if w.lower().startswith("--ai:") else ""
            if rest:
                ai_words.append(rest)
        elif ai_words is not None:
            ai_words.append(w)
        elif a.url is None and looks_like_url(w):
            a.url = clean_url(w)
        else:
            name_words.append(w)
        k += 1

    a.name = normalize_name("_".join(name_words))
    if ai_words is not None:
        a.ai = " ".join(ai_words).strip()
        if not a.ai:
            raise UsageError("`--ai` needs a description, e.g. `/emojify doge --ai shiba in sunglasses`")
        if a.url and not a.starter:  # "/emojify x https://img --ai make it a pirate"
            a.starter, a.url = a.url, None
    return a
