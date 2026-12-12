"""Search Apple Podcasts directory, parse RSS feeds and download podcast episodes. No UI code lives here."""

from dataclasses import dataclass
from email.utils import parsedate_to_datetime
import html
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

import diagnostics
from music_import import cover_size
import system
from progress import counted, percent
import updates
from version import __version__
from i18n import tr

SUBSCRIPTIONS_FILE = system.DATA / "podcasts.json"

REQUEST_TIMEOUT = 12
DOWNLOAD_TIMEOUT = 30
# Long-running shows with full show notes reach tens of MB; past this the feed is refused rather than parsed.
MAX_FEED_BYTES = 32 * 1024 * 1024
MAX_COVER_BYTES = 16 * 1024 * 1024
MAX_EPISODE_BYTES = 512 * 1024 * 1024

ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"
_HTML_TAG = re.compile(r"<[^>]+>")
_CJK = re.compile(r"[\u3400-\u9fff\uac00-\ud7af]")


# What a subscription's downloads are imported as. The user decides; a LibriVox book starts as an audiobook.
KINDS = ("podcast", "audiobook")
LIBRIVOX_API = "https://librivox.org/api/feed/audiobooks/"


@dataclass(frozen=True)
class PodcastShow:
    title: str
    author: str
    feed_url: str
    cover_url: str = ""
    genre: str = ""
    kind: str = ""  # "audiobook" for a LibriVox book; empty when the directory does not say


@dataclass(frozen=True)
class PodcastEpisode:
    title: str
    audio_url: str
    mime_type: str
    published: int  # Unix timestamp (seconds), 0 if unknown
    duration_s: int
    description: str
    guid: str
    image_url: str = ""
    is_video: bool = False

    @property
    def duration_text(self):
        if self.duration_s <= 0:
            return ""
        h, rem = divmod(self.duration_s, 3600)
        m, s = divmod(rem, 60)
        return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


@dataclass(frozen=True)
class PodcastFeed:
    title: str
    author: str
    feed_url: str
    cover_url: str
    episodes: tuple[PodcastEpisode, ...]


def _show_key(title, author):
    title, author = (title or "").strip().casefold(), (author or "").strip().casefold()
    return ("show", title, author) if title and author else None


class PodcastSyncIndex:
    """Match episode IDs within their feed, not by title across the entire library."""

    def __init__(self, rows=()):
        self.guids = set()
        self.titles = set()
        self.titles_without_guid = set()
        for rss, show, author, guid, title in rows:
            # Older entries may lack the feed URL. Require both show name and author in that case.
            scope = ("feed", rss.strip()) if rss and rss.strip() else _show_key(show, author)
            if scope is None:
                continue
            if guid:
                self.guids.add((scope, guid))
            if title:
                key = scope, title.strip().casefold()
                self.titles.add(key)
                if not guid:
                    self.titles_without_guid.add(key)

    def contains(self, feed, episode):
        scopes = tuple(scope for scope in (
            ("feed", feed.feed_url.strip()) if feed.feed_url and feed.feed_url.strip() else None,
            _show_key(feed.title, feed.author),
        ) if scope is not None)
        guid = episode.guid
        title = episode.title.strip().casefold() if episode.title else ""
        if guid and any((scope, guid) in self.guids for scope in scopes):
            return True
        # When both records have a GUID, a title match must not hide a different episode.
        titles = self.titles_without_guid if guid else self.titles
        return bool(title) and any((scope, title) in titles for scope in scopes)


@dataclass(frozen=True)
class PodcastSubscription:
    title: str
    author: str
    feed_url: str
    cover_url: str = ""
    added_at: int = 0
    kind: str = "podcast"

    @property
    def is_audiobook(self):
        return self.kind == "audiobook"


def is_librivox(feed_url):
    return (urlparse(feed_url or "").hostname or "").lower() in ("librivox.org", "www.librivox.org")


def default_kind(feed_url):
    return "audiobook" if is_librivox(feed_url) else "podcast"


def load_subscriptions(path=SUBSCRIPTIONS_FILE):
    """Read saved podcast subscriptions from disk. Returns an empty list if absent or unreadable."""
    file = Path(path)
    if not file.is_file():
        return []
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    seen = set()
    items = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        url = str(entry.get("feed_url") or "").strip()
        title = str(entry.get("title") or "").strip()
        if not url or not title or url in seen:
            continue
        seen.add(url)
        items.append(PodcastSubscription(
            title=title,
            author=str(entry.get("author") or "").strip(),
            feed_url=url,
            cover_url=str(entry.get("cover_url") or "").strip(),
            added_at=int(entry.get("added_at") or 0),
            kind=entry.get("kind") if entry.get("kind") in KINDS else default_kind(url),
        ))
    return items


def save_subscriptions(subscriptions, path=SUBSCRIPTIONS_FILE):
    file = Path(path)
    file.parent.mkdir(parents=True, exist_ok=True)
    payload = [
        {
            "title": s.title,
            "author": s.author,
            "feed_url": s.feed_url,
            "cover_url": s.cover_url,
            "added_at": s.added_at,
            "kind": s.kind,
        }
        for s in subscriptions
    ]
    file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def add_subscription(show_or_feed, path=SUBSCRIPTIONS_FILE, *, kind=None):
    """Add or update a podcast subscription by feed_url and return the updated list.

    kind is what its downloads are imported as; when not given, an existing subscription keeps its own and a new
    one takes the show's (a LibriVox book is an audiobook, anything else a podcast).
    """
    url = _validate_http_url(show_or_feed.feed_url)
    subs = load_subscriptions(path)
    existing = next((s for s in subs if s.feed_url == url), None)
    if kind not in KINDS:
        kind = existing.kind if existing else getattr(show_or_feed, "kind", None)
        kind = kind if kind in KINDS else default_kind(url)
    entry = PodcastSubscription(
        title=(show_or_feed.title or "").strip() or (existing.title if existing else tr("未命名播客")),
        author=(show_or_feed.author or "").strip() or (existing.author if existing else ""),
        feed_url=url,
        cover_url=(show_or_feed.cover_url or "").strip() or (existing.cover_url if existing else ""),
        added_at=existing.added_at if existing else int(time.time()),
        kind=kind,
    )
    updated = [entry if s.feed_url == url else s for s in subs] if existing else [entry, *subs]
    save_subscriptions(updated, path)
    return updated


def remove_subscription(feed_url, path=SUBSCRIPTIONS_FILE):
    subs = [s for s in load_subscriptions(path) if s.feed_url != feed_url]
    save_subscriptions(subs, path)
    return subs


def _user_agent():
    return f"ClassicDrop/{__version__} ({updates.PROJECT_URL})"


def _validate_http_url(url):
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(tr("请输入以 http:// 或 https:// 开头的有效地址。"))
    return parsed.geturl()


def _http_read(url, *, accept="*/*", timeout=REQUEST_TIMEOUT, max_bytes=MAX_FEED_BYTES):
    url = _validate_http_url(url)
    req = Request(url, headers={"Accept": accept, "User-Agent": _user_agent()})
    with urlopen(req, timeout=timeout, context=updates._ssl_context()) as resp:
        data = resp.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(tr("下载内容超过大小限制。"))
        return data


def _upgrade_artwork(url):
    if not url:
        return ""
    return re.sub(r"/\d+x\d+bb\.(jpg|jpeg|png)$", "/600x600bb.jpg", url, flags=re.I)


def search_podcasts(query, *, limit=12):
    """Search public Apple Podcasts catalog and return shows with RSS feed URLs."""
    term = (query or "").strip()
    if not term:
        return []
    countries = ("cn", "hk", "us") if _CJK.search(term) else ("us", "hk")
    seen = set()
    results = []
    last_error = None
    succeeded = 0
    for country in countries:
        params = {"term": term, "media": "podcast", "entity": "podcast", "country": country, "limit": str(limit)}
        url = "https://itunes.apple.com/search?" + urlencode(params)
        try:
            raw = _http_read(url, accept="application/json", max_bytes=2 * 1024 * 1024)
            payload = json.loads(raw.decode("utf-8", "replace"))
            succeeded += 1
        except (OSError, ValueError, HTTPError, URLError) as exc:
            last_error = exc
            continue
        for item in payload.get("results", ()):
            feed_url = (item.get("feedUrl") or "").strip()
            title = (item.get("collectionName") or item.get("trackName") or "").strip()
            if not feed_url or not title or feed_url in seen:
                continue
            seen.add(feed_url)
            art = _upgrade_artwork(item.get("artworkUrl600") or item.get("artworkUrl100") or "")
            results.append(PodcastShow(
                title=title,
                author=(item.get("artistName") or "").strip(),
                feed_url=feed_url,
                cover_url=art,
                genre=(item.get("primaryGenreName") or "").strip(),
            ))
            if len(results) >= limit:
                return results
    if not succeeded and last_error is not None:
        raise RuntimeError(diagnostics.friendly_error(last_error)) from last_error
    return results


def search_librivox(query, *, limit=20):
    """Search LibriVox, the volunteer-read public-domain audiobook catalogue, by title start and author's surname.

    Every book has an RSS feed with its sections in reading order, so it opens like a podcast feed.
    """
    term = (query or "").strip()
    if not term:
        return []
    books, seen, last_error, succeeded = [], set(), None, 0
    # The API matches whole fields only: "^" makes the title a prefix match, authors match by surname.
    for field, value in (("title", "^" + term), ("author", term)):
        params = {field: value, "format": "json", "extended": "1", "limit": str(limit)}
        try:
            raw = _http_read(LIBRIVOX_API + "?" + urlencode(params), accept="application/json",
                             max_bytes=8 * 1024 * 1024, timeout=20)
            payload = json.loads(raw.decode("utf-8", "replace"))
            succeeded += 1
        except HTTPError as exc:
            if exc.code == 404:  # LibriVox answers "could not be found" with 404
                succeeded += 1
                continue
            last_error = exc
            continue
        except (OSError, ValueError, URLError) as exc:
            last_error = exc
            continue
        for book in payload.get("books") or () if isinstance(payload, dict) else ():
            show = _librivox_show(book)
            if show is not None and show.feed_url not in seen:
                seen.add(show.feed_url)
                books.append(show)
    if not succeeded and last_error is not None:
        raise RuntimeError(diagnostics.friendly_error(last_error)) from last_error
    return books[:limit]


def _librivox_show(book):
    if not isinstance(book, dict):
        return None
    feed_url = str(book.get("url_rss") or "").strip()
    title = _clean_html(str(book.get("title") or ""))
    if not title or not feed_url.startswith("https://") or not is_librivox(feed_url):
        return None
    authors = [" ".join(p for p in (str(a.get("first_name") or "").strip(), str(a.get("last_name") or "").strip()) if p)
               for a in book.get("authors") or () if isinstance(a, dict)]
    archive = str(book.get("url_iarchive") or "").rstrip("/").rsplit("/", 1)[-1]
    cover = f"https://archive.org/services/img/{archive}" if re.fullmatch(r"[\w.\-]+", archive or "") else ""
    details = [str(book.get(k) or "").strip() for k in ("language", "totaltime")]
    sections = str(book.get("num_sections") or "").strip()
    if sections.isdigit():
        details.append(tr("{sections} 章", sections=sections))
    return PodcastShow(title=title, author=tr("、").join(a for a in authors if a), feed_url=feed_url, cover_url=cover,
                       genre=" · ".join(d for d in details if d), kind="audiobook")


_LIBRIVOX_TITLE = re.compile(r"^(?P<title>.+?) by (?P<author>.+?)(?:\s*\([^()]*\d[^()]*\))?$")


def _clean_html(text):
    plain = _HTML_TAG.sub(" ", html.unescape(text or ""))
    return re.sub(r"\s+", " ", plain).strip()


def _parse_pubdate(text):
    value = (text or "").strip()
    if not value:
        return 0
    try:
        dt = parsedate_to_datetime(value)
        return max(0, int(dt.timestamp()))
    except (TypeError, ValueError, OverflowError):
        return 0


def _parse_itunes_duration(text):
    value = (text or "").strip()
    if not value:
        return 0
    if value.isdigit():
        return int(value)
    parts = value.split(":")
    if all(p.isdigit() for p in parts):
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    return 0


def _child_text(node, *tags):
    for tag in tags:
        found = node.find(tag)
        if found is not None and found.text and found.text.strip():
            return found.text.strip()
    return ""


def parse_feed_xml(xml_bytes, feed_url="", *, limit=None):
    """Parse an RSS 2.0 / iTunes podcast XML payload into a PodcastFeed, newest episode first.

    Feeds list their items newest first or oldest first, so the order comes from pubDate; items without a date
    keep their feed order after the dated ones. limit keeps only that many of the newest.
    """
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise ValueError(tr("无法解析该 RSS 播客订阅源，请确认链接是否为有效的 XML。")) from exc
    channel = root.find("channel")
    if channel is None:
        raise ValueError(tr("订阅源中缺少 channel 频道信息。"))
    show_title = _clean_html(_child_text(channel, "title")) or tr("未命名播客")
    show_author = _clean_html(_child_text(channel, f"{{{ITUNES_NS}}}author", "managingEditor", "author"))
    if is_librivox(feed_url):
        # "Pride and Prejudice by Jane Austen (1775 - 1817)", author "LibriVox": the book and its writer instead.
        named = _LIBRIVOX_TITLE.match(show_title)
        if named:
            show_title, show_author = named["title"].strip(), named["author"].strip()
    cover_url = ""
    it_img = channel.find(f"{{{ITUNES_NS}}}image")
    if it_img is not None and it_img.attrib.get("href"):
        cover_url = it_img.attrib["href"].strip()
    if not cover_url:
        cover_url = _child_text(channel, "image/url")

    episodes = []
    for item in channel.findall("item"):
        enclosure = item.find("enclosure")
        if enclosure is None:
            continue
        media_url = (enclosure.attrib.get("url") or "").strip()
        if not media_url or not media_url.startswith(("http://", "https://")):
            continue
        mime = (enclosure.attrib.get("type") or "").strip().lower()
        path_suffix = Path(urlparse(media_url).path).suffix.lower()
        is_video = mime.startswith("video/") or path_suffix in (".mp4", ".m4v", ".mov")
        if mime and not (mime.startswith("audio/") or mime.startswith("video/") or "octet-stream" in mime):
            continue
        title = _clean_html(_child_text(item, "title")) or tr("未命名单集")
        pub = _parse_pubdate(_child_text(item, "pubDate"))
        dur = _parse_itunes_duration(_child_text(item, f"{{{ITUNES_NS}}}duration"))
        desc = _clean_html(_child_text(item, f"{{{ITUNES_NS}}}summary", "description"))[:400]
        guid = _child_text(item, "guid") or media_url
        ep_img = ""
        ep_it_img = item.find(f"{{{ITUNES_NS}}}image")
        if ep_it_img is not None and ep_it_img.attrib.get("href"):
            ep_img = ep_it_img.attrib["href"].strip()
        episodes.append(PodcastEpisode(
            title=title,
            audio_url=media_url,
            mime_type=mime,
            published=pub,
            duration_s=dur,
            description=desc,
            guid=guid,
            image_url=ep_img or cover_url,
            is_video=is_video,
        ))

    episodes.sort(key=lambda episode: -episode.published)  # stable: undated items stay in feed order, last
    if limit is not None:
        episodes = episodes[:limit]
    return PodcastFeed(
        title=show_title,
        author=show_author,
        feed_url=feed_url,
        cover_url=cover_url,
        episodes=tuple(episodes),
    )


def fetch_feed(url, *, limit=None):
    url = _validate_http_url(url)
    xml_bytes = _http_read(url, accept="application/rss+xml, application/xml, text/xml, */*", max_bytes=MAX_FEED_BYTES)
    return parse_feed_xml(xml_bytes, feed_url=url, limit=limit)


def download_cover(url):
    if not url:
        return None
    try:
        data = _http_read(url, accept="image/*", max_bytes=MAX_COVER_BYTES)
        cover_size(data)
        return data
    except Exception:
        return None


def _episode_suffix(episode):
    path_suffix = Path(urlparse(episode.audio_url).path).suffix.lower()
    if path_suffix in (".mp3", ".m4a", ".mp4", ".m4v", ".wav", ".flac", ".aac", ".mov"):
        return ".m4a" if path_suffix == ".aac" else path_suffix
    if "mpeg" in episode.mime_type or "mp3" in episode.mime_type:
        return ".mp3"
    if "video" in episode.mime_type:
        return ".mp4"
    if "mp4" in episode.mime_type or "m4a" in episode.mime_type or "aac" in episode.mime_type:
        return ".m4a"
    return ".mp4" if episode.is_video else ".mp3"


def set_track_number(path, number, total):
    """Number a downloaded chapter so the iPod lists a book's chapters in reading order. Best effort."""
    try:
        from mutagen import File as MutagenFile
        audio = MutagenFile(path, easy=True)
        if audio is None:
            return
        if audio.tags is None:
            audio.add_tags()
        audio["tracknumber"] = f"{number}/{total}"
        audio.save()
    except Exception as exc:
        diagnostics.log.info("未能给下载的章节写入序号：%s", exc)


def download_episode(episode, dest_dir, *, index=1, total=1, report=None, cancelled=None):
    """Publish an enclosure only after a complete download, with optional progress."""
    url = _validate_http_url(episode.audio_url)
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", episode.title)[:80].strip(" .") or f"episode-{index}"
    suffix = _episode_suffix(episode)
    dest = dest_dir / f"{index:02d} - {safe}{suffix}"
    req = Request(url, headers={"User-Agent": _user_agent()})
    tmp = None
    incomplete = tr("播客文件下载不完整，请重试：{title}", title=episode.title)
    try:
        with urlopen(req, timeout=DOWNLOAD_TIMEOUT, context=updates._ssl_context()) as resp:
            # We never sent a Range request; a partial response is not a complete enclosure.
            if getattr(resp, "status", None) == 206:
                raise ValueError(incomplete)
            header_len = resp.headers.get("Content-Length")
            expected = int(header_len) if header_len and header_len.isdigit() else None
            if expected is not None and expected > MAX_EPISODE_BYTES:
                raise ValueError(tr("该期播客文件超过 512 MB 上限。"))
            written = 0
            last_mark = -1
            with NamedTemporaryFile(dir=dest_dir, prefix=".episode-", suffix=".part", delete=False) as out:
                tmp = Path(out.name)
                while True:
                    if cancelled and cancelled():
                        return None
                    chunk = resp.read(128 * 1024)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > MAX_EPISODE_BYTES:
                        raise ValueError(tr("该期播客文件超过 512 MB 上限。"))
                    if expected is not None and written > expected:
                        raise ValueError(incomplete)
                    out.write(chunk)
                    if report:
                        if expected:
                            pct = min(100, int(written * 100 / expected))
                            if pct != last_mark and (pct == 100 or pct - last_mark >= 5):
                                last_mark = pct
                                report(percent(tr("下载播客 {index}/{total} · {title} · {pct}%", index=index, total=total, title=episode.title, pct=pct), pct))
                        elif written // (1024 * 1024) != last_mark:
                            last_mark = written // (1024 * 1024)
                            report(counted(tr("下载播客 {index}/{total} · {title}（{value:.1f} MB）", index=index, total=total, title=episode.title, value=written / 2**20), index, total))
        if not written:
            raise ValueError(tr("播客音频下载为空：{title}", title=episode.title))
        if expected is not None and written != expected:
            raise ValueError(incomplete)
        if cancelled and cancelled():
            return None
        os.replace(tmp, dest)
        return dest
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
