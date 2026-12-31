"""Search public music catalogs for album metadata and cover artwork. No UI code lives here."""

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
import json
import re
from threading import Lock
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, urlencode, urlparse
from urllib.request import Request, urlopen

import diagnostics
from music_import import cover_size
import opencc_chars
import updates
from version import __version__
from i18n import tr

REQUEST_TIMEOUT = 8
IMAGE_TIMEOUT = 12
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_IMAGE_BYTES = 16 * 1024 * 1024
MAX_CACHE_ITEMS = 128
AUTO_SELECT_SCORE = 52.0

DEFAULT_COVER_REGION = "auto"
COVER_REGIONS = {
    "auto": "自动（智能）",
    "hk": "中国香港 (HK)",
    "tw": "中国台湾 (TW)",
    "cn": "中国大陆 (CN)",
    "jp": "日本 (JP)",
    "us": "美国 (US)",
    "gb": "英国 (UK)",
}
COUNTRY_BADGES = {
    "hk": "HK",
    "tw": "TW",
    "cn": "CN",
    "jp": "JP",
    "us": "US",
    "gb": "UK",
}
_REGION_ALIASES = {"uk": "gb"}


def normalize_region(region):
    """Normalize an Apple Music storefront code (accepting 'uk' as 'gb')."""
    key = (region or "").strip().lower()
    key = _REGION_ALIASES.get(key, key)
    return key if key in COVER_REGIONS else DEFAULT_COVER_REGION

ALLOWED_IMAGE_HOSTS = (
    "mzstatic.com",
    "dzcdn.net",
    "deezer.com",
    "coverartarchive.org",
    "archive.org",
)

_BRACKET_NOISE = re.compile(
    r"[\[(【（]\s*(?:[^\]\)】）]*?(?:flac|alac|ape|wav|mp3|dsd|dsf|dff|hi-?res|lossless|无损|無損|"
    r"24\s*bit|16\s*bit|44\.1|48\s*k|88\.2|96\s*k|192\s*k|320\s*k|cd\s*\d+|disc\s*\d+|"
    r"sacd|xrcd|shm-?cd|hqcd|lpcd|remaster(?:ed)?|deluxe|web)\b[^\]\)】）]*)\s*[\])】）]",
    re.I,
)
_TRAILING_DISC = re.compile(r"[\s\-–—._]*(?:cd|disc|disk|碟|碟片)\s*0*\d+\s*$", re.I)
_LEADING_YEAR = re.compile(r"^(?:\[(?:19|20)\d{2}\]|【(?:19|20)\d{2}】|(?:19|20)\d{2}(?=\s*[-–—._\s]))[\s\-–—._]*")
_LEADING_TRACK = re.compile(r"^\d{1,3}[\s.\-–—]+")
_NON_WORD = re.compile(r"[\W_]+", re.UNICODE)
_KANA = re.compile(r"[\u3040-\u30ff]")
_CJK = re.compile(r"[\u3400-\u9fff\uac00-\ud7af]")
_SPAM_WORDS = ("karaoke", "tribute", "lullaby", "ringtone", "piano cover", "instrumental cover",
               "karaoke version", "伴奏", "铃声", "翻唱")
_LIVE_WORDS = ("(live", "[live", "live at", "live in", "演唱会", "演唱會", "in concert")



def _char_map(pairs):
    return {ord(pairs[i]): pairs[i + 1] for i in range(0, len(pairs), 2)}


# 简体/繁體 character tables from OpenCC (see opencc_chars.py). _TO_SIMPLIFIED folds every 繁體 character for
# matching. _TO_SIMPLIFIED_SAFE leaves out the characters 简体 text uses too (乾, 於…), so it can rewrite names.
_TO_TRADITIONAL = _char_map(opencc_chars.S2T)
_TO_SIMPLIFIED = _char_map(opencc_chars.T2S)
_TO_SIMPLIFIED_SAFE = {code: ch for code, ch in _TO_SIMPLIFIED.items() if chr(code) not in opencc_chars.T2S_SHARED}
_SIMPLIFIED_ONLY = frozenset(_TO_TRADITIONAL).difference(map(ord, opencc_chars.S2T_SHARED))
_TRADITIONAL_ONLY = frozenset(_TO_SIMPLIFIED_SAFE)

_QQ_COVER = re.compile(r"(/music/photo_new/T002R)\d+x\d+(M000)", re.I)

_CACHE_LOCK = Lock()
_IMAGE_CACHE: OrderedDict[str, bytes] = OrderedDict()


class CoverSearchError(RuntimeError):
    """Raised when every online music catalog failed to respond."""


@dataclass(frozen=True)
class AlbumCandidate:
    source: str
    album: str
    artist: str
    year: str = ""
    track_count: int = 0
    thumb_url: str = ""
    cover_url: str = ""
    score: float = 0.0
    track_name: str = ""
    country: str = ""

    @property
    def summary(self):
        parts = [self.artist] if self.artist else []
        if self.track_name and _norm(self.track_name) != _norm(self.album):
            parts.append(tr("含曲目「{track_name}」", track_name=self.track_name))
        if self.year:
            parts.append(self.year)
        if self.track_count:
            parts.append(tr("{track_count} 首", track_count=self.track_count))
        if self.source:
            badge = COUNTRY_BADGES.get(self.country)
            parts.append(f"{self.source} · {badge}" if badge else self.source)
        return " · ".join(parts)


@dataclass(frozen=True)
class AlbumTarget:
    key: object
    artist: str
    album: str
    title: str = ""
    count: int = 1

    @property
    def display_name(self):
        if self.artist and self.album:
            return f"{self.artist} — {self.album}"
        if self.album:
            return self.album
        if self.artist and self.title:
            return f"{self.artist} — {self.title}"
        return self.title or self.artist or tr("未命名专辑")

    @property
    def query(self):
        return default_query(self.artist, self.album, self.title)


def clean_text(text, *, strip_track=False):
    """Strip common rip/format/disc clutter from folder or tag text for cleaner online search."""
    value = unicodedata.normalize("NFKC", (text or "").strip())
    value = _BRACKET_NOISE.sub(" ", value)
    value = _LEADING_YEAR.sub("", value)
    if strip_track:
        value = _LEADING_TRACK.sub("", value)
    value = _TRAILING_DISC.sub("", value)
    return re.sub(r"\s+", " ", value).strip(" -–—._")


def default_query(artist="", album="", title=""):
    """Build a concise search query from local artist, album and representative track title."""
    a = clean_text(artist)
    alb = clean_text(album)
    t = clean_text(title, strip_track=True)
    if a and alb:
        if alb.casefold().startswith(a.casefold()):
            return alb
        return f"{a} {alb}"
    if alb:
        return alb
    if a and t:
        if t.casefold().startswith(a.casefold()):
            return t
        return f"{a} {t}"
    return t or a


def _norm(text):
    folded = unicodedata.normalize("NFKC", text or "").casefold().translate(_TO_SIMPLIFIED)
    return _NON_WORD.sub("", folded)


def _chinese_script(text):
    """'hans' or 'hant' when the text has characters only that script uses and none only the other uses, else ''."""
    codes = set(map(ord, text or ""))
    hans = not codes.isdisjoint(_SIMPLIFIED_ONLY)
    hant = not codes.isdisjoint(_TRADITIONAL_ONLY)
    return "" if hans == hant else ("hans" if hans else "hant")


def _other_script(text):
    """The text written in the other Chinese script, or "" when that changes nothing or the text is Japanese."""
    if not text or _KANA.search(text) or not _CJK.search(text):
        return ""
    variant = text.translate(_TO_SIMPLIFIED if _chinese_script(text) == "hant" else _TO_TRADITIONAL)
    return "" if variant == text else variant


def _in_simplified(candidate):
    """The candidate with the 繁體-only characters of its names in 简体. Names with kana stay as they are."""
    def convert(text):
        return text if not text or _KANA.search(text) else text.translate(_TO_SIMPLIFIED_SAFE)
    return replace(candidate, album=convert(candidate.album), artist=convert(candidate.artist),
                   track_name=convert(candidate.track_name))


def _allowed_image_url(url):
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    return any(host == suffix or host.endswith("." + suffix) for suffix in ALLOWED_IMAGE_HOSTS)


def _user_agent():
    return f"ClassicDrop/{__version__} ({updates.PROJECT_URL})"


def _http_get(url, *, accept="application/json", timeout=REQUEST_TIMEOUT, max_bytes=MAX_JSON_BYTES):
    request = Request(url, headers={"Accept": accept, "User-Agent": _user_agent()})
    with urlopen(request, timeout=timeout, context=updates._ssl_context()) as response:
        final_url = response.geturl() or url
        data = response.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(tr("响应内容超过大小限制。"))
        return data, final_url


def _itunes_artwork(url, size):
    if not url or not url.startswith("https://"):
        return ""
    return re.sub(r"/\d+x\d+bb\.(jpg|jpeg|png)$", f"/{size}x{size}bb.jpg", url, flags=re.I)


def _search_itunes(query, *, country, entity, limit=8):
    params = {
        "term": query,
        "country": country,
        "media": "music",
        "entity": entity,
        "limit": str(limit),
    }
    if country in ("hk", "tw"):
        params["lang"] = "zh_cn"
    url = "https://itunes.apple.com/search?" + urlencode(params)
    raw, _ = _http_get(url, timeout=REQUEST_TIMEOUT)
    payload = json.loads(raw.decode("utf-8", "replace"))
    results = []
    for rank, item in enumerate(payload.get("results", ())):
        art100 = item.get("artworkUrl100") or item.get("artworkUrl60") or ""
        cover_url = _itunes_artwork(art100, 600)
        thumb_url = _itunes_artwork(art100, 200) or art100
        if not cover_url or not _allowed_image_url(cover_url):
            continue
        album = (item.get("collectionName") or item.get("trackName") or "").strip()
        artist = (item.get("artistName") or "").strip()
        if not album:
            continue
        year = str(item.get("releaseDate") or "")[:4]
        if not year.isdigit():
            year = ""
        count = int(item.get("trackCount") or 0)
        track_name = (item.get("trackName") or "").strip() if entity == "song" else ""
        # Keep the search engine's own relevance order as a small tie-breaker.
        results.append((rank, AlbumCandidate(
            source="Apple Music",
            album=album,
            artist=artist,
            year=year,
            track_count=count,
            thumb_url=thumb_url,
            cover_url=cover_url,
            track_name=track_name,
            country=country,
        )))
    return results


def _search_deezer(query, *, limit=8):
    url = "https://api.deezer.com/search/album?" + urlencode({"q": query, "limit": str(limit)})
    raw, _ = _http_get(url, timeout=REQUEST_TIMEOUT)
    payload = json.loads(raw.decode("utf-8", "replace"))
    results = []
    for rank, item in enumerate(payload.get("data", ())):
        cover_url = item.get("cover_xl") or item.get("cover_big") or item.get("cover_medium") or ""
        thumb_url = item.get("cover_medium") or item.get("cover_big") or cover_url
        if not cover_url or not _allowed_image_url(cover_url):
            continue
        album = (item.get("title") or "").strip()
        artist = ((item.get("artist") or {}).get("name") or "").strip()
        if not album:
            continue
        count = int(item.get("nb_tracks") or 0)
        results.append((rank, AlbumCandidate(
            source="Deezer",
            album=album,
            artist=artist,
            year="",
            track_count=count,
            thumb_url=thumb_url,
            cover_url=cover_url,
        )))
    return results


def _search_deezer_tracks(query, *, limit=8):
    url = "https://api.deezer.com/search/track?" + urlencode({"q": query, "limit": str(limit)})
    raw, _ = _http_get(url, timeout=REQUEST_TIMEOUT)
    payload = json.loads(raw.decode("utf-8", "replace"))
    results = []
    for rank, item in enumerate(payload.get("data", ())):
        alb = item.get("album") or {}
        cover_url = alb.get("cover_xl") or alb.get("cover_big") or alb.get("cover_medium") or ""
        thumb_url = alb.get("cover_medium") or alb.get("cover_big") or cover_url
        if not cover_url or not _allowed_image_url(cover_url):
            continue
        track_name = (item.get("title") or "").strip()
        album = (alb.get("title") or track_name).strip()
        artist = ((item.get("artist") or {}).get("name") or "").strip()
        if not album:
            continue
        results.append((rank, AlbumCandidate(
            source="Deezer",
            album=album,
            artist=artist,
            year="",
            track_count=0,
            thumb_url=thumb_url,
            cover_url=cover_url,
            track_name=track_name,
        )))
    return results


def _search_musicbrainz(query, *, artist="", album="", limit=6):
    if artist and album:
        mb_query = f'release:"{album}" AND artist:"{artist}"'
    else:
        mb_query = query
    url = "https://musicbrainz.org/ws/2/release/?" + urlencode({"query": mb_query, "fmt": "json", "limit": str(limit)})
    raw, _ = _http_get(url, timeout=REQUEST_TIMEOUT)
    payload = json.loads(raw.decode("utf-8", "replace"))
    results = []
    for rank, rel in enumerate(payload.get("releases", ())):
        mbid = (rel.get("id") or "").strip()
        caa = rel.get("cover-art-archive") or {}
        if not mbid or not caa.get("front"):
            continue
        album_name = (rel.get("title") or "").strip()
        credits = rel.get("artist-credit") or ()
        artist_name = "".join(
            (c.get("name") or (c.get("artist") or {}).get("name") or "") + (c.get("joinphrase") or "")
            for c in credits if isinstance(c, dict)
        ).strip()
        if not album_name:
            continue
        year = str(rel.get("date") or "")[:4]
        if not year.isdigit():
            year = ""
        count = int(rel.get("track-count") or 0)
        base = f"https://coverartarchive.org/release/{quote(mbid, safe='')}"
        results.append((rank, AlbumCandidate(
            source="MusicBrainz",
            album=album_name,
            artist=artist_name,
            year=year,
            track_count=count,
            thumb_url=f"{base}/front-250",
            cover_url=f"{base}/front-500",
        )))
    return results


def _similarity(wanted, actual):
    if not wanted or not actual:
        return 0.0
    if wanted == actual:
        return 1.0
    if wanted in actual or actual in wanted:
        shorter = min(len(wanted), len(actual))
        longer = max(len(wanted), len(actual))
        return 0.72 + 0.28 * (shorter / longer)
    return SequenceMatcher(None, wanted, actual).ratio()


def _image_identity(url):
    parsed = urlparse(url)
    return (parsed.path or url).lower()


def _score_candidate(candidate, rank, *, query, artist="", album="", title="", preferred_country=""):
    q_norm = _norm(query)
    a_norm = _norm(artist)
    alb_norm = _norm(album)
    t_norm = _norm(title)
    cand_alb = _norm(candidate.album)
    cand_art = _norm(candidate.artist)
    cand_track = _norm(candidate.track_name)
    combined = cand_art + cand_alb

    if a_norm and alb_norm:
        score = 52.0 * _similarity(alb_norm, cand_alb) + 36.0 * _similarity(a_norm, cand_art)
    elif alb_norm:
        score = 78.0 * _similarity(alb_norm, cand_alb) + 10.0 * _similarity(q_norm, combined)
    elif a_norm and t_norm:
        if cand_track:
            score = 46.0 * _similarity(t_norm, cand_track) + 42.0 * _similarity(a_norm, cand_art)
        else:
            score = 48.0 * _similarity(a_norm, cand_art) + 34.0 * _similarity(t_norm, cand_alb)
    elif t_norm and cand_track:
        score = 84.0 * _similarity(t_norm, cand_track)
    else:
        score = 78.0 * max(_similarity(q_norm, combined), _similarity(q_norm, cand_alb))

    # When both album and song title were entered, let a strong track-name match rescue noisy album tags.
    if t_norm and cand_track:
        track_sim = _similarity(t_norm, cand_track)
        if alb_norm:
            track_score = (46.0 * track_sim + 40.0 * _similarity(a_norm, cand_art)) if a_norm else 80.0 * track_sim
            if track_sim >= 0.75:
                score = max(score, track_score)
            else:
                score += 8.0 * track_sim

    # Catalog search-engine relevance rank bonus (helps cross-script matches like 简/繁 or zh/en).
    score += max(0.0, 14.0 - rank * 2.0)
    if candidate.source == "Apple Music":
        score += 5.0
        if preferred_country and candidate.country == preferred_country:
            score += 3.0

    # Penalize tribute/karaoke spam (and lightly de-prioritize live recordings) unless explicitly requested.
    low_query = f"{query} {artist} {album} {title}".casefold()
    low_cand = f"{candidate.artist} {candidate.album} {candidate.track_name}".casefold()
    if any(word in low_cand and word not in low_query for word in _SPAM_WORDS):
        score -= 38.0
    if any(word in low_cand and word not in low_query for word in _LIVE_WORDS):
        score -= 8.0
    return round(max(0.0, min(score, 100.0)), 1)


def search_albums(query="", *, artist="", album="", title="", limit=10, include_songs=False,
                  region=DEFAULT_COVER_REGION):
    """Query Apple Music (iTunes), Deezer and fallback MusicBrainz for matching album covers and metadata."""
    cleaned = clean_text(query) or default_query(artist, album, title)
    clean_title = clean_text(title, strip_track=True)
    song_query = default_query(artist, "", clean_title) if clean_title else ""
    if not cleaned and not song_query:
        return []
    primary = cleaned or song_query
    norm_region = normalize_region(region)
    if norm_region != DEFAULT_COVER_REGION:
        countries = (norm_region,)
        preferred_country = norm_region
    else:
        has_kana = bool(_KANA.search(primary + " " + song_query))
        has_cjk = bool(_CJK.search(primary + " " + song_query))
        countries = ("jp", "hk") if has_kana else (("hk", "cn", "tw") if has_cjk else ("us", "gb"))
        preferred_country = ""
    search_songs = (not clean_text(album)) or (include_songs and bool(song_query))

    primary_limit = 10 if preferred_country else 8

    def catalog_tasks(text, song_text):
        tasks = []
        if text:
            tasks += [
                ("iTunes-" + code, lambda c=code, lim=(primary_limit if idx == 0 else 6), q=text: _search_itunes(
                    q, country=c, entity="album", limit=lim))
                for idx, code in enumerate(countries)
            ]
            tasks.append(("Deezer", lambda q=text: _search_deezer(q, limit=8)))
        if search_songs and song_text:
            tasks.append(("iTunes-song", lambda c=countries[0], q=song_text: _search_itunes(
                q, country=c, entity="song", limit=8)))
            tasks.append(("Deezer-track", lambda q=song_text: _search_deezer_tracks(q, limit=6)))
        return tasks

    def score_all(hits):
        return [
            replace(cand, score=_score_candidate(
                cand, rank, query=primary, artist=artist, album=album, title=title,
                preferred_country=preferred_country,
            ))
            for rank, cand in hits
        ]

    song_text = song_query or primary
    raw_hits, errors, succeeded = _run_searches(catalog_tasks(primary, song_text))

    # The catalogs don't match 简体 with 繁體, so search once more in the other script when nothing matched well.
    if succeeded and all(c.score < AUTO_SELECT_SCORE for c in score_all(raw_hits)):
        hits, failures, answered = _run_searches(catalog_tasks(_other_script(primary), _other_script(song_text)))
        raw_hits += hits
        errors += failures
        succeeded += answered

    # Fallback to MusicBrainz + Cover Art Archive when primary catalogs found fewer than 2 hits.
    if len(raw_hits) < 2:
        try:
            raw_hits.extend(_search_musicbrainz(primary, artist=clean_text(artist), album=clean_text(album), limit=6))
            succeeded += 1
        except (OSError, ValueError, HTTPError, URLError) as exc:
            diagnostics.log.info("在线封面检索 MusicBrainz 失败：%s", exc)
            errors.append(exc)

    if not succeeded and errors:
        raise CoverSearchError(diagnostics.friendly_error(errors[0])) from errors[0]

    scored = score_all(raw_hits)
    scored.sort(key=lambda c: (
        -c.score,
        bool(preferred_country and c.country != preferred_country),
        c.source != "Apple Music",
        c.album.casefold(),
        c.country,
        c.cover_url,
    ))

    # Deduplicate by artwork path (ignoring CDN shard host) and normalized (artist, album),
    # while allowing up to 2 genuinely distinct Apple Music cover editions for the same album.
    seen_imgs = set()
    seen_keys = {}
    unique = []
    for cand in scored:
        img_id = _image_identity(cand.cover_url)
        key = (_norm(cand.artist), _norm(cand.album))
        if img_id in seen_imgs:
            continue
        if key[1] and key in seen_keys:
            if cand.source != "Apple Music" or seen_keys[key] >= 2:
                continue
        seen_imgs.add(img_id)
        if key[1]:
            seen_keys[key] = seen_keys.get(key, 0) + 1
        unique.append(cand)
        if len(unique) >= limit:
            break
    # Results follow the script of what was typed: a 简体 search shows (and fills in) 简体 names.
    if _chinese_script(" ".join((primary, song_query, artist, album, title))) == "hans":
        unique = [_in_simplified(cand) for cand in unique]
    return unique


def _run_searches(tasks):
    """Run catalog searches in parallel and return (hits, errors, number of searches that answered)."""
    hits, errors, answered = [], [], 0
    if not tasks:
        return hits, errors, answered
    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        futures = {pool.submit(fn): name for name, fn in tasks}
        for fut in as_completed(futures):
            name = futures[fut]
            try:
                hits.extend(fut.result())
                answered += 1
            except (OSError, ValueError, HTTPError, URLError) as exc:
                diagnostics.log.info("在线封面检索 %s 失败：%s", name, exc)
                errors.append(exc)
    return hits, errors, answered


def download_image(url):
    """Download and validate an album cover/thumbnail from an allowed HTTPS image host, with session cache."""
    if not _allowed_image_url(url):
        raise ValueError(tr("不支持的封面图片来源地址。"))
    with _CACHE_LOCK:
        cached = _IMAGE_CACHE.get(url)
        if cached is not None:
            _IMAGE_CACHE.move_to_end(url)
            return cached
    data, final_url = _http_get(url, accept="image/*", timeout=IMAGE_TIMEOUT, max_bytes=MAX_IMAGE_BYTES)
    if not _allowed_image_url(final_url):
        raise ValueError(tr("封面图片跳转到了不受支持的地址。"))
    # Validate image dimensions and format before caching or returning.
    cover_size(data)
    with _CACHE_LOCK:
        _IMAGE_CACHE[url] = data
        _IMAGE_CACHE.move_to_end(url)
        while len(_IMAGE_CACHE) > MAX_CACHE_ITEMS:
            _IMAGE_CACHE.popitem(last=False)
    return data


def image_source_name(url):
    """What to call the site a pasted image address points to."""
    host = (urlparse(url).hostname or "").lower()
    if host in ("y.gtimg.cn", "y.qq.com"):
        return tr("QQ 音乐")
    if host.endswith(".music.126.net"):
        return tr("网易云音乐")
    return host


def _larger_cover_url(url):
    """QQ 音乐 and 网易云音乐 pages show small thumbnails. The same addresses also serve an 800×800 cover."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host in ("y.gtimg.cn", "y.qq.com") and _QQ_COVER.search(parsed.path):
        return parsed._replace(scheme="https", path=_QQ_COVER.sub(r"\g<1>800x800\g<2>", parsed.path)).geturl()
    if host.endswith(".music.126.net"):
        query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True) if key != "param"]
        return parsed._replace(scheme="https", query=urlencode(query + [("param", "800y800")])).geturl()
    return url


def download_pasted_image(url):
    """Download an image from an address the user pasted. Unlike search results, any http(s) host is allowed,
    since the user chose it. Known QQ 音乐 and 网易云音乐 thumbnails are fetched at 800×800 first."""
    url = (url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(tr("图片地址要以 http:// 或 https:// 开头。"))

    def fetch(address):
        data, final_url = _http_get(address, accept="image/*", timeout=IMAGE_TIMEOUT, max_bytes=MAX_IMAGE_BYTES)
        if urlparse(final_url).scheme not in ("http", "https"):
            raise ValueError(tr("封面图片跳转到了不受支持的地址。"))
        cover_size(data)
        return data

    larger = _larger_cover_url(url)
    if larger != url:
        try:
            return fetch(larger)
        except Exception as exc:
            diagnostics.log.info("粘贴的图片地址取大图失败，改用原地址：%s", exc)
    return fetch(url)


def clear_cache():
    with _CACHE_LOCK:
        _IMAGE_CACHE.clear()
