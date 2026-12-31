#!/usr/bin/env python3
"""Mirror posts from a public Telegram channel to your own channel via Bot API.

How it works:
  1. Scrape the public preview page https://t.me/s/<channel> (no login needed).
  2. Detect new or edited posts from the source channel.
  3. Post or edit messages in the target channel through a Telegram bot.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import logging
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup, Comment, NavigableString, Tag

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB = str(BASE_DIR / "mirror.db")

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
WEB_BASE = "https://t.me/s/{channel}"
TG_BASE = "https://api.telegram.org/bot{token}/{method}"

TEXT_LIMIT = 4000       # Bot API limit is 4096, keep some margin
CAPTION_LIMIT = 1000    # Bot API limit is 1024, keep some margin
REQUEST_TIMEOUT = 60

# Rows with these target_kind values have not been posted by the bot yet.
UNPUBLISHED_KINDS = ("skipped", "duplicate")

log = logging.getLogger("kleebot")


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

@dataclass
class Config:
    sources: list[str]
    keywords: list[str]
    poll_interval: int
    post_existing: bool
    show_source: bool
    dedupe_target: bool
    dedupe_channel: str
    link_with_url: bool
    replace_channels: dict[str, str]
    sticker: str
    sticker_delay: int
    db_path: str
    bot_token: str
    target_chat: str


def load_env_file(path: Path) -> None:
    """Simple .env loader without extra dependencies."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "y")


def normalize_channel(raw: str) -> str:
    value = raw.strip()
    value = re.sub(r"^https?://", "", value, flags=re.I)
    value = re.sub(r"^(t\.me|telegram\.me)/", "", value, flags=re.I)
    value = re.sub(r"^s/", "", value, flags=re.I)
    value = value.split("?", 1)[0].split("/", 1)[0]
    value = value.lstrip("@").strip()
    return value.lower()


def load_config(need_bot: bool = True) -> Config:
    raw_sources = os.getenv("SOURCE_CHANNELS", "")
    sources: list[str] = []
    for part in raw_sources.split(","):
        if not part.strip():
            continue
        channel = normalize_channel(part)
        if not re.fullmatch(r"[a-z0-9_]{3,}", channel):
            raise ValueError(
                f"Channel '{part.strip()}' is not a valid public username "
                "(use @username or https://t.me/username, not an invite link)."
            )
        if channel not in sources:
            sources.append(channel)
    if not sources:
        raise ValueError(
            "SOURCE_CHANNELS is not set. Example: SOURCE_CHANNELS=@channel_rom1,@channel_rom2"
        )

    keywords = [k.strip().lower() for k in os.getenv("KEYWORDS", "").split(",") if k.strip()]

    try:
        poll_interval = max(10, int(os.getenv("POLL_INTERVAL", "60")))
    except ValueError:
        raise ValueError("POLL_INTERVAL must be a number of seconds (minimum 10).") from None

    bot_token = os.getenv("BOT_TOKEN", "").strip()
    target_chat = os.getenv("TARGET_CHAT", "").strip()
    if need_bot and (not bot_token or not target_chat):
        raise ValueError("BOT_TOKEN and TARGET_CHAT must be set in .env.")

    dedupe_target = env_flag("DEDUPE_TARGET", False)
    dedupe_channel = ""
    if dedupe_target and need_bot:
        raw_preview = os.getenv("TARGET_PREVIEW", "").strip() or target_chat
        candidate = normalize_channel(raw_preview)
        if re.fullmatch(r"[a-z0-9_]{3,}", candidate):
            dedupe_channel = candidate
        else:
            raise ValueError(
                "DEDUPE_TARGET=1 requires the target channel to have a public username. "
                "Set TARGET_CHAT=@username (not -100...) or set TARGET_PREVIEW=@username."
            )

    replace_channels: dict[str, str] = {}
    for item in os.getenv("REPLACE_CHANNELS", "").split(","):
        item = item.strip()
        if not item:
            continue
        if "=" not in item:
            raise ValueError("REPLACE_CHANNELS format: @old=@new,@old2=@new2")
        old, _, new = item.partition("=")
        old_user = old.strip().lstrip("@").lower()
        new_user = new.strip().lstrip("@")
        if not re.fullmatch(r"[a-z0-9_]{3,}", old_user) or not re.fullmatch(
            r"[A-Za-z0-9_]{3,}", new_user
        ):
            raise ValueError(f"Invalid REPLACE_CHANNELS entry: '{item}'")
        replace_channels[old_user] = new_user

    sticker = os.getenv("STICKER_ID", "").strip()
    try:
        sticker_delay = max(0, int(os.getenv("STICKER_DELAY", "30")))
    except ValueError:
        raise ValueError("STICKER_DELAY must be a number of seconds (minimum 0).") from None

    return Config(
        sources=sources,
        keywords=keywords,
        poll_interval=poll_interval,
        post_existing=env_flag("POST_EXISTING", False),
        show_source=env_flag("SHOW_SOURCE", True),
        dedupe_target=dedupe_target,
        dedupe_channel=dedupe_channel,
        link_with_url=env_flag("LINK_WITH_URL", False),
        replace_channels=replace_channels,
        sticker=sticker,
        sticker_delay=sticker_delay,
        db_path=os.getenv("DB_PATH", "").strip() or DEFAULT_DB,
        bot_token=bot_token,
        target_chat=target_chat,
    )


# --------------------------------------------------------------------------- #
# Parsing t.me/s/<channel> pages
# --------------------------------------------------------------------------- #

FORMAT_TAGS = {
    "b", "strong", "i", "em", "u", "ins", "s", "strike", "del",
    "code", "pre", "blockquote", "tg-spoiler",
}


@dataclass
class Post:
    channel: str           # channel from config (DB key)
    source_channel: str    # channel from the data-post attribute
    msg_id: int
    text_html: str
    plain: str
    photos: list[str]
    has_video: bool
    formatted_html: str = ""   # render_node output with cfg (if available)

    @property
    def content_hash(self) -> str:
        raw = "\x1f".join([self.text_html, *self.photos, "video" if self.has_video else ""])
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def tme_username(href: str) -> str | None:
    """Extract the username from https://t.me/<username> links (not posts/invites)."""
    try:
        parts = urlsplit(href)
    except ValueError:
        return None
    if parts.netloc.lower() not in ("t.me", "telegram.me", "www.t.me"):
        return None
    segments = [seg for seg in parts.path.split("/") if seg]
    if len(segments) == 1 and re.fullmatch(r"[A-Za-z0-9_]{3,}", segments[0]):
        return segments[0]
    return None


def render_node(node, cfg: Config | None = None) -> str:
    """Convert Telegram preview HTML elements into Bot API supported HTML.

    When cfg is given, apply extra formatting:
      - LINK_WITH_URL: labeled links are shown as "Label (url)".
      - REPLACE_CHANNELS: old channel mentions/links are replaced with new ones.
    """
    if isinstance(node, Comment):
        return ""
    if isinstance(node, NavigableString):
        text = str(node)
        if cfg is not None and cfg.replace_channels:
            for old_user, new_user in cfg.replace_channels.items():
                text = re.sub(
                    rf"@{re.escape(old_user)}\b", "@" + new_user, text, flags=re.I
                )
        return html.escape(text, quote=False)
    if not isinstance(node, Tag):
        return ""

    name = node.name.lower()
    if name == "br":
        return "\n"
    if name == "tg-emoji":  # custom emoji -> plain emoji
        return "".join(render_node(c, cfg) for c in node.children)
    if name == "i" and "emoji" in (node.get("class") or []):
        return html.escape(node.get_text(), quote=False)

    inner = "".join(render_node(c, cfg) for c in node.children)

    if name == "a":
        href = (node.get("href") or "").strip()
        if href.startswith("/"):
            href = "https://t.me" + href

        if not href.startswith(("http://", "https://", "tg://")):
            return inner

        if cfg is not None:
            label = node.get_text(" ", strip=True)
            is_mention = label.startswith("@") and re.fullmatch(
                r"@[A-Za-z0-9_]{3,}", label
            )
            if is_mention:
                mention_user = label[1:].lower()
                if mention_user in cfg.replace_channels:
                    new_user = cfg.replace_channels[mention_user]
                    return (
                        f'<a href="https://t.me/{html.escape(new_user, quote=True)}">'
                        f"@{html.escape(new_user)}</a>"
                    )
            link_user = tme_username(href)
            if link_user and link_user.lower() in cfg.replace_channels:
                new_user = cfg.replace_channels[link_user.lower()]
                href = f"https://t.me/{new_user}"
            if cfg.link_with_url and not is_mention:
                safe_href = html.escape(href, quote=True)
                return (
                    f'{inner} (<a href="{safe_href}">'
                    f"{html.escape(href)}</a>)"
                )

        return f'<a href="{html.escape(href, quote=True)}">{inner}</a>'
    if name == "span" and "tg-spoiler" in (node.get("class") or []):
        return f"<tg-spoiler>{inner}</tg-spoiler>"
    if name in FORMAT_TAGS:
        return f"<{name}>{inner}</{name}>"
    return inner


def ensure_footer_spacing(formatted_html: str) -> str:
    """Ensure there is one blank line before the footer "By ..." line."""
    result = re.sub(r"\n*<b>By</b>", "\n\n<b>By</b>", formatted_html, count=1)
    if result != formatted_html:
        result = result.lstrip("\n")
    return result


def format_post_html(cfg: Config, post: Post) -> str:
    """Final post HTML formatted for the target channel."""
    if post.formatted_html:
        return post.formatted_html
    if not post.text_html:
        return ""
    # Fallback when formatted_html was not computed during parsing. BeautifulSoup
    # collapses consecutive blank lines on re-parse, so protect them first.
    placeholder = "\ue000"
    protected = re.sub(
        r"\n{2,}", lambda m: placeholder * len(m.group(0)), post.text_html
    )
    soup = BeautifulSoup(protected, "html.parser")
    rendered = render_node(soup, cfg).strip().replace(placeholder, "\n")
    return ensure_footer_spacing(rendered)


PHOTO_STYLE_RE = re.compile(r"background-image\s*:\s*url\(['\"]?([^'\")]+)['\"]?\)")


def parse_posts(
    channel: str, page_html: str, cfg: Config | None = None
) -> list[Post]:
    soup = BeautifulSoup(page_html, "html.parser")
    posts: list[Post] = []

    for msg in soup.select("div.tgme_widget_message[data-post]"):
        data_post = msg.get("data-post", "")
        if "/" not in data_post:
            continue
        post_channel, id_str = data_post.rsplit("/", 1)
        try:
            msg_id = int(id_str)
        except ValueError:
            continue

        text_el = msg.select_one(".tgme_widget_message_text")
        if text_el is not None:
            text_html = render_node(text_el).strip()
            plain = text_el.get_text(" ", strip=True)
            formatted_html = (
                ensure_footer_spacing(render_node(text_el, cfg).strip())
                if cfg is not None
                else ""
            )
        else:
            text_html = ""
            plain = ""
            formatted_html = ""

        photos: list[str] = []
        for ph in msg.select(".tgme_widget_message_photo_wrap"):
            match = PHOTO_STYLE_RE.search(ph.get("style", ""))
            if match:
                photos.append(match.group(1))

        has_video = bool(msg.select_one("video, .tgme_widget_message_video_player"))

        posts.append(
            Post(
                channel=channel,
                source_channel=post_channel,
                msg_id=msg_id,
                text_html=text_html,
                plain=plain,
                photos=photos,
                has_video=has_video,
                formatted_html=formatted_html,
            )
        )

    posts.sort(key=lambda p: p.msg_id)
    return posts


def fetch_posts(channel: str, cfg: Config | None = None) -> list[Post]:
    url = WEB_BASE.format(channel=channel)
    resp = requests.get(
        url,
        headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
        timeout=30,
    )
    resp.raise_for_status()
    return parse_posts(channel, resp.text, cfg)


# --------------------------------------------------------------------------- #
# HTML utilities: visible length & safe truncation
# --------------------------------------------------------------------------- #

TOKEN_RE = re.compile(r"<[^>]+>|[^<]+")


def visible_len(value: str) -> int:
    total = 0
    for token in TOKEN_RE.findall(value):
        if not token.startswith("<"):
            total += len(html.unescape(token))
    return total


def truncate_html(value: str, limit: int, suffix: str = "…") -> str:
    """Truncate HTML without breaking tags or exceeding the visible character limit."""
    if limit <= 0:
        return ""
    if visible_len(value) <= limit:
        return value

    budget = max(0, limit - len(suffix))
    out: list[str] = []
    stack: list[str] = []
    used = 0
    truncated = False

    for token in TOKEN_RE.findall(value):
        if token.startswith("<"):
            if token.startswith("</"):
                name = token[2:-1].strip().lower()
                for idx in range(len(stack) - 1, -1, -1):
                    if stack[idx] == name:
                        while len(stack) > idx:
                            out.append(f"</{stack.pop()}>")
                        break
            else:
                raw = token[1:-1].strip()
                if raw.endswith("/"):
                    continue
                name = raw.split()[0].lower()
                stack.append(name)
                out.append(token)
            continue

        text = html.unescape(token)
        remaining = budget - used
        if remaining <= 0:
            truncated = True
            break
        if len(text) <= remaining:
            out.append(html.escape(text, quote=False))
            used += len(text)
        else:
            out.append(html.escape(text[:remaining], quote=False))
            used += remaining
            truncated = True
            break

    while stack:
        out.append(f"</{stack.pop()}>")
    result = "".join(out)
    return result + suffix if truncated else result


# --------------------------------------------------------------------------- #
# Dedupe: check whether content already exists in the target channel (manual admin posts)
# --------------------------------------------------------------------------- #

def normalize_url(url: str) -> str:
    """Normalize URLs so ?usp=sharing, trailing slashes, and http/https do not differ."""
    parts = urlsplit(url.strip())
    scheme = "https" if parts.scheme.lower() in ("http", "https") else parts.scheme.lower()
    netloc = parts.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    path = parts.path.rstrip("/")
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() != "usp"
    ]
    return urlunsplit((scheme, netloc, path, urlencode(query), ""))


def extract_download_links(post: Post) -> set[str]:
    """Extract links from anchors labeled 'Download' (including 'Link Download', 'Unduh')."""
    if not post.text_html:
        return set()
    soup = BeautifulSoup(post.text_html, "html.parser")
    links: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        label = anchor.get_text(" ", strip=True).lower()
        if "download" in label or "unduh" in label:
            href = normalize_url(html.unescape(anchor["href"]))
            if href.startswith(("http://", "https://")):
                links.add(href)
    return links


def find_duplicate(post: Post, target_posts: list[Post]) -> Post | None:
    """Duplicate when the source post's Download link already exists in the target channel."""
    src_downloads = extract_download_links(post)
    if not src_downloads:
        return None
    for target in reversed(target_posts):
        if src_downloads & extract_download_links(target):
            return target
    return None


# --------------------------------------------------------------------------- #
# Bot API
# --------------------------------------------------------------------------- #

class TelegramError(RuntimeError):
    def __init__(self, method: str, description: str, code: int | None = None):
        self.method = method
        self.description = description
        self.code = code
        super().__init__(f"{method}: {description}" + (f" (code {code})" if code else ""))


class Bot:
    def __init__(self, token: str):
        self.token = token
        self.session = requests.Session()

    def call(self, method: str, payload: dict | None = None, files: dict | None = None):
        url = TG_BASE.format(token=self.token, method=method)
        resp = self.session.post(url, data=payload, files=files, timeout=REQUEST_TIMEOUT)
        try:
            data = resp.json()
        except ValueError:
            raise TelegramError(method, f"HTTP {resp.status_code}: {resp.text[:200]}") from None
        if not data.get("ok"):
            raise TelegramError(
                method,
                data.get("description", "unknown error"),
                data.get("error_code"),
            )
        return data["result"]

    def send_message(self, chat_id: str, text: str):
        return self.call(
            "sendMessage",
            payload={
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": "true",
            },
        )

    def send_photo(self, chat_id: str, photo, caption: str | None = None):
        data: dict[str, str] = {"chat_id": chat_id}
        files = None
        if isinstance(photo, (bytes, bytearray)):
            files = {"photo": ("photo.jpg", bytes(photo), "image/jpeg")}
        else:
            data["photo"] = str(photo)
        if caption:
            data["caption"] = caption
            data["parse_mode"] = "HTML"
        return self.call("sendPhoto", payload=data, files=files)

    def send_sticker(self, chat_id: str, sticker: str):
        if os.path.isfile(sticker):
            with open(sticker, "rb") as handle:
                content = handle.read()
            files = {"sticker": (os.path.basename(sticker), content)}
            return self.call("sendSticker", payload={"chat_id": chat_id}, files=files)
        return self.call("sendSticker", payload={"chat_id": chat_id, "sticker": sticker})

    def edit_text(self, chat_id: str, message_id: int, text: str):
        return self.call(
            "editMessageText",
            payload={
                "chat_id": chat_id,
                "message_id": message_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": "true",
            },
        )

    def edit_caption(self, chat_id: str, message_id: int, caption: str):
        return self.call(
            "editMessageCaption",
            payload={
                "chat_id": chat_id,
                "message_id": message_id,
                "caption": caption,
                "parse_mode": "HTML",
            },
        )

    def delete_message(self, chat_id: str, message_id: int) -> None:
        try:
            self.call("deleteMessage", payload={"chat_id": chat_id, "message_id": message_id})
        except (TelegramError, requests.RequestException):
            pass


def download_photo(url: str) -> bytes | None:
    try:
        resp = requests.get(
            url,
            headers={"User-Agent": USER_AGENT, "Referer": "https://t.me/"},
            timeout=30,
        )
        resp.raise_for_status()
        return resp.content
    except requests.RequestException as exc:
        log.warning("Failed to download photo (%s); trying to send using the direct URL.", exc)
        return None


# --------------------------------------------------------------------------- #
# Database state
# --------------------------------------------------------------------------- #

SCHEMA = """
CREATE TABLE IF NOT EXISTS mirrors (
    source        TEXT NOT NULL,
    source_msg_id INTEGER NOT NULL,
    content_hash  TEXT NOT NULL,
    target_chat   TEXT,
    target_msg_id INTEGER,
    target_kind   TEXT NOT NULL DEFAULT 'skipped',
    extra_msg_id  INTEGER,
    updated_at    INTEGER NOT NULL,
    PRIMARY KEY (source, source_msg_id)
);
"""


def connect_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute(SCHEMA)
    conn.commit()
    return conn


def get_state(conn: sqlite3.Connection, source: str, msg_id: int):
    return conn.execute(
        "SELECT * FROM mirrors WHERE source = ? AND source_msg_id = ?",
        (source, msg_id),
    ).fetchone()


def channel_known_count(conn: sqlite3.Connection, source: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM mirrors WHERE source = ?", (source,)
    ).fetchone()[0]


def save_post(
    conn: sqlite3.Connection,
    post: Post,
    kind: str,
    target_chat: str | None = None,
    target_msg_id: int | None = None,
    extra_msg_id: int | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO mirrors
            (source, source_msg_id, content_hash, target_chat, target_msg_id,
             target_kind, extra_msg_id, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source, source_msg_id) DO UPDATE SET
            content_hash  = excluded.content_hash,
            target_chat   = COALESCE(excluded.target_chat, mirrors.target_chat),
            target_msg_id = COALESCE(excluded.target_msg_id, mirrors.target_msg_id),
            target_kind   = excluded.target_kind,
            extra_msg_id  = COALESCE(excluded.extra_msg_id, mirrors.extra_msg_id),
            updated_at    = excluded.updated_at
        """,
        (
            post.channel, post.msg_id, post.content_hash, target_chat,
            target_msg_id, kind, extra_msg_id, int(time.time()),
        ),
    )


def update_hash(conn: sqlite3.Connection, post: Post) -> None:
    conn.execute(
        "UPDATE mirrors SET content_hash = ?, updated_at = ? WHERE source = ? AND source_msg_id = ?",
        (post.content_hash, int(time.time()), post.channel, post.msg_id),
    )


# --------------------------------------------------------------------------- #
# Posting / editing logic
# --------------------------------------------------------------------------- #

def matches_keywords(post: Post, keywords: list[str]) -> bool:
    if not keywords:
        return True
    haystack = post.plain.lower()
    return any(keyword in haystack for keyword in keywords)


def make_credit(cfg: Config, post: Post) -> str:
    if not cfg.show_source:
        return ""
    url = f"https://t.me/{post.source_channel}/{post.msg_id}"
    return f'\n\n🔗 <a href="{html.escape(url, quote=True)}">Source</a>'


def publish_post(cfg: Config, bot: Bot, post: Post) -> tuple[str, int, int | None]:
    """Send a post to the target channel. Returns (kind, target_msg_id, extra_msg_id)."""
    credit = make_credit(cfg, post)
    body = format_post_html(cfg, post)
    full_text = (body + credit).strip()

    if post.photos:
        photo_url = post.photos[0]
        photo_bytes = download_photo(photo_url)
        photo_arg = photo_bytes if photo_bytes is not None else photo_url

        if visible_len(full_text) <= CAPTION_LIMIT:
            try:
                result = bot.send_photo(
                    cfg.target_chat, photo_arg,
                    caption=truncate_html(full_text, CAPTION_LIMIT),
                )
                return "photo", int(result["message_id"]), None
            except TelegramError as exc:
                log.warning(
                    "Failed to send photo %s/%s (%s); falling back to text.",
                    post.source_channel, post.msg_id, exc,
                )
        else:
            try:
                result = bot.send_photo(cfg.target_chat, photo_arg)
                if not full_text:
                    return "photo", int(result["message_id"]), None
                try:
                    txt = bot.send_message(
                        cfg.target_chat, truncate_html(full_text, TEXT_LIMIT)
                    )
                except Exception:
                    bot.delete_message(cfg.target_chat, int(result["message_id"]))
                    raise
                return "photo+text", int(txt["message_id"]), int(result["message_id"])
            except (TelegramError, requests.RequestException) as exc:
                log.warning(
                    "Failed to send photo+text %s/%s (%s); falling back to text.",
                    post.source_channel, post.msg_id, exc,
                )

    if not full_text:
        raise ValueError("post has neither text nor photo")
    result = bot.send_message(cfg.target_chat, truncate_html(full_text, TEXT_LIMIT))
    return "text", int(result["message_id"]), None


def edit_post(cfg: Config, bot: Bot, post: Post, row: sqlite3.Row):
    """Edit a post that was already sent.

    Returns None when the edit is done (or nothing changed), or
    (kind, target_msg_id, extra_msg_id) when the post must be sent again.
    """
    credit = make_credit(cfg, post)
    body = format_post_html(cfg, post)
    full_text = (body + credit).strip()
    target_chat = row["target_chat"] or cfg.target_chat
    target_id = int(row["target_msg_id"])
    kind = row["target_kind"]

    try:
        if kind == "photo":
            caption = full_text or credit.strip()
            bot.edit_caption(target_chat, target_id, truncate_html(caption, CAPTION_LIMIT))
        else:  # "text" or "photo+text"
            if full_text:
                bot.edit_text(target_chat, target_id, truncate_html(full_text, TEXT_LIMIT))
        return None
    except TelegramError as exc:
        desc = exc.description.lower()
        if "message is not modified" in desc:
            return None
        if (
            "message to edit not found" in desc
            or "message can't be edited" in desc
            or "message_id_invalid" in desc
        ):
            log.warning(
                "Old post %s/%s cannot be edited (%s); republishing as a new post.",
                post.source_channel, post.msg_id, exc.description,
            )
            return publish_post(cfg, bot, post)
        raise


def sync_channel(cfg: Config, bot: Bot, conn: sqlite3.Connection, channel: str) -> None:
    posts = fetch_posts(channel, cfg)
    if not posts:
        log.warning(
            "Channel @%s: no posts found (wrong username / private channel / "
            "public preview disabled?).", channel,
        )
        return

    known = channel_known_count(conn, channel)
    if known == 0 and not cfg.post_existing:
        for post in posts:
            save_post(conn, post, "skipped")
        conn.commit()
        log.info(
            "Channel @%s: %d existing posts marked as seen (not posted). "
            "New posts will be posted automatically from now on.",
            channel, len(posts),
        )
        return

    target_posts: list[Post] | None = None
    target_fetch_failed = False

    def get_target_posts() -> list[Post]:
        nonlocal target_posts, target_fetch_failed
        if target_posts is None and not target_fetch_failed:
            try:
                target_posts = fetch_posts(cfg.dedupe_channel)
                if not target_posts:
                    log.warning(
                        "Dedupe: preview for @%s is empty/unreadable; dedupe disabled.",
                        cfg.dedupe_channel,
                    )
            except Exception as exc:
                target_fetch_failed = True
                target_posts = []
                log.warning(
                    "Dedupe: failed to fetch preview for @%s (%s); continuing without dedupe.",
                    cfg.dedupe_channel, exc,
                )
        return target_posts or []

    def is_unpublished(row) -> bool:
        return row is None or row["target_kind"] in UNPUBLISHED_KINDS

    # First-run batches (POST_EXISTING=1) are posted without sticker/delay.
    is_backfill = known == 0

    posted = edited = skipped = 0
    for post in posts:
        row = get_state(conn, channel, post.msg_id)
        if row is not None and row["content_hash"] == post.content_hash:
            continue

        wants = matches_keywords(post, cfg.keywords)
        has_content = bool(post.text_html or post.photos)

        if not wants or not has_content:
            if is_unpublished(row):
                save_post(conn, post, "skipped")
            else:
                update_hash(conn, post)
            skipped += 1
            conn.commit()
            continue

        if is_unpublished(row):
            if cfg.dedupe_target:
                dup = find_duplicate(post, get_target_posts())
                if dup is not None:
                    save_post(conn, post, "duplicate")
                    conn.commit()
                    skipped += 1
                    log.info(
                        "DEDUPE %s/%s download link already exists in @%s (post id %s); skipped.",
                        post.source_channel, post.msg_id, cfg.dedupe_channel, dup.msg_id,
                    )
                    continue
            if cfg.sticker and not is_backfill:
                try:
                    bot.send_sticker(cfg.target_chat, cfg.sticker)
                except (TelegramError, requests.RequestException) as exc:
                    log.warning(
                        "Failed to send sticker for %s/%s (%s); posting without delay.",
                        post.source_channel, post.msg_id, exc,
                    )
                else:
                    log.info(
                        "Sticker sent for %s/%s; waiting %ss before posting.",
                        post.source_channel, post.msg_id, cfg.sticker_delay,
                    )
                    if cfg.sticker_delay > 0:
                        time.sleep(cfg.sticker_delay)
            kind, target_id, extra = publish_post(cfg, bot, post)
            save_post(conn, post, kind, cfg.target_chat, target_id, extra)
            posted += 1
            log.info(
                "POSTED %s/%s -> %s msg_id=%s (%s)",
                post.source_channel, post.msg_id, cfg.target_chat, target_id, kind,
            )
        else:
            new_state = edit_post(cfg, bot, post, row)
            if new_state is None:
                update_hash(conn, post)
                log.info(
                    "EDITED %s/%s -> msg_id=%s",
                    post.source_channel, post.msg_id, row["target_msg_id"],
                )
            else:
                kind, target_id, extra = new_state
                save_post(conn, post, kind, cfg.target_chat, target_id, extra)
                log.info(
                    "EDITED (republished) %s/%s -> msg_id=%s",
                    post.source_channel, post.msg_id, target_id,
                )
            edited += 1
        conn.commit()

    if posted or edited or skipped:
        log.info(
            "Channel @%s done: %d new, %d edited, %d skipped.",
            channel, posted, edited, skipped,
        )


# --------------------------------------------------------------------------- #
# Command-line
# --------------------------------------------------------------------------- #

def cmd_check(cfg: Config, limit: int) -> int:
    for channel in cfg.sources:
        posts = fetch_posts(channel)
        print(f"\n=== @{channel} ({len(posts)} posts visible in preview) ===")
        if not posts:
            print("  (empty: wrong username, private channel, or preview disabled)")
            continue
        for post in posts[-limit:]:
            media = []
            if post.photos:
                media.append(f"{len(post.photos)} photo")
            if post.has_video:
                media.append("video")
            media_s = ", ".join(media) if media else "text"
            snippet = re.sub(r"\s+", " ", post.plain)[:100]
            print(f"  [{post.msg_id:>6}] {media_s:<15} | {snippet or '(no text)'}")
    return 0


def cmd_sticker_pack(bot: Bot, raw_name: str) -> int:
    name = re.sub(r"^https?://", "", raw_name.strip(), flags=re.I)
    name = re.sub(r"^(t\.me|telegram\.me)/addstickers/", "", name, flags=re.I)
    name = name.split("?", 1)[0].strip("/")
    try:
        data = bot.call("getStickerSet", payload={"name": name})
    except TelegramError as exc:
        print(f"Failed to get sticker pack '{name}': {exc}")
        return 1
    stickers = data.get("stickers", [])
    print(f"{data.get('title', name)} — {len(stickers)} stickers")
    for idx, sticker in enumerate(stickers, 1):
        print(
            f"{idx:2d}. emoji={sticker.get('emoji', '-')} | "
            f"file_id={sticker.get('file_id')}"
        )
    print("\nPut the file_id of your chosen sticker in .env:\nSTICKER_ID=<file_id>")
    return 0


def cmd_get_sticker(bot: Bot) -> int:
    updates = bot.call(
        "getUpdates",
        payload={"limit": 100, "allowed_updates": '["message","channel_post"]'},
    )
    stickers = []
    for update in updates:
        for key in ("message", "channel_post", "edited_message", "edited_channel_post"):
            payload = update.get(key)
            if isinstance(payload, dict) and isinstance(payload.get("sticker"), dict):
                stickers.append(payload["sticker"])
    if not stickers:
        print("No sticker found in recent updates.")
        print("Send a sticker to the bot in a private chat (or post it in the target channel),")
        print("then run `python3 mirror.py --get-sticker` again.")
        return 1
    sticker = stickers[-1]
    print("emoji:", sticker.get("emoji", "-"), "| set:", sticker.get("set_name", "-"))
    print("Put this line in .env:\nSTICKER_ID=" + str(sticker.get("file_id")))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Mirror a public Telegram channel to your own channel via a bot."
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--check", action="store_true",
        help="show recent source posts and exit without sending anything",
    )
    group.add_argument(
        "--test", action="store_true",
        help="send a test message to the target channel and exit",
    )
    group.add_argument(
        "--get-sticker", action="store_true",
        help="print the file_id of the latest sticker sent to the bot, then exit",
    )
    parser.add_argument(
        "--sticker-pack", metavar="NAME",
        help="list sticker file_ids from a sticker pack (name or t.me/addstickers/ link), then exit",
    )
    parser.add_argument("--once", action="store_true", help="poll once and exit")
    parser.add_argument(
        "--limit", type=int, default=5,
        help="number of posts shown by --check (default 5)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    load_env_file(BASE_DIR / ".env")

    try:
        cfg = load_config(need_bot=not args.check)
    except ValueError as exc:
        log.error("%s", exc)
        return 2

    if args.check:
        try:
            return cmd_check(cfg, max(1, args.limit))
        except requests.RequestException as exc:
            log.error("Failed to fetch channel page: %s", exc)
            return 1

    bot = Bot(cfg.bot_token)

    if args.get_sticker:
        try:
            return cmd_get_sticker(bot)
        except (TelegramError, requests.RequestException) as exc:
            log.error("Failed to fetch updates: %s", exc)
            return 1

    if args.sticker_pack:
        try:
            return cmd_sticker_pack(bot, args.sticker_pack)
        except requests.RequestException as exc:
            log.error("Failed to fetch sticker pack: %s", exc)
            return 1

    if args.test:
        try:
            bot.send_message(
                cfg.target_chat,
                "✅ Mirror bot test succeeded. The bot can post to this channel.",
            )
            log.info("Test message sent to %s.", cfg.target_chat)
            return 0
        except (TelegramError, requests.RequestException) as exc:
            log.error("Failed to send test message: %s", exc)
            return 1

    conn = connect_db(cfg.db_path)
    had_error = False
    try:
        if args.once:
            for channel in cfg.sources:
                try:
                    sync_channel(cfg, bot, conn, channel)
                except Exception as exc:
                    had_error = True
                    log.error("Failed to sync @%s: %s", channel, exc)
            return 1 if had_error else 0

        log.info(
            "Watching: %s -> %s (interval %ss, keywords: %s)",
            ", ".join("@" + s for s in cfg.sources), cfg.target_chat,
            cfg.poll_interval, ", ".join(cfg.keywords) or "(all posts)",
        )
        while True:
            for channel in cfg.sources:
                try:
                    sync_channel(cfg, bot, conn, channel)
                except KeyboardInterrupt:
                    raise
                except Exception as exc:
                    log.error("Failed to sync @%s: %s", channel, exc)
            time.sleep(cfg.poll_interval)
    except KeyboardInterrupt:
        log.info("Stopped.")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
