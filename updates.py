"""Find a newer release on GitHub (with CNB mirror fallback) and download its installer. No interface code lives here."""

import hashlib
import json
import os
import re
import ssl
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from version import __version__
import cpuarch
import diagnostics
import system
import i18n
from i18n import tr

REPOSITORY = "pretenderlu/ClassicDrop"
PROJECT_URL = "https://github.com/" + REPOSITORY
MIRROR_HOST = "https://cnb.cool"
MIRROR_RELEASES_URL = f"{MIRROR_HOST}/{REPOSITORY}/-/releases"
CNB_WEB_ACCEPT = "application/vnd.cnb.web+json"
DOWNLOAD_TIMEOUT = 25
# A connection that keeps a trickle going never hits DOWNLOAD_TIMEOUT; less than this much in STALL_SECONDS
# counts as stuck and the next address is tried, continuing from what has arrived.
STALL_SECONDS = 60
STALL_BYTES = 256 * 1024


def environment_lines(device=""):
    """Version, OS build and iPod model; nothing that identifies the user. Shared with the feedback report."""
    return [tr("- ClassicDrop：v{version}", version=__version__), tr("- 系统：{value}", value=system.os_label()),
            tr("- 架构：{value}", value=cpuarch.describe()), tr("- iPod：{value}", value=device or tr('未连接'))]


def issue_url(device=""):
    """New-issue page with the environment filled in and a placeholder for the copied diagnostics."""
    body = "\n".join([tr("## 问题描述"), "", "", tr("## 复现步骤"), "", "", tr("## 环境"), *environment_lines(device), "",
                      tr("## 诊断信息"), "", tr("（已复制到剪贴板，请粘贴到这里）"), ""])
    return PROJECT_URL + "/issues/new?" + urlencode({"body": body})


INSTALLER = re.compile(r"ClassicDropSetup-[\w.\-]+\.exe")
MAC_DMG = re.compile(r"ClassicDrop-macOS-(arm64|x64)-[\w.\-]+\.dmg")


def mac_arch():
    """Hardware arch for the DMG choice: Apple Silicon even when the app runs under Rosetta."""
    return "arm64" if cpuarch.host_arch() == "ARM64" else "x64"


class UpdateError(RuntimeError):
    pass


class _IncompleteDownload(Exception):
    """The stream ended before the expected size; usually a dropped connection, so worth retrying."""


class _StalledDownload(Exception):
    """Data stopped arriving, or arrives too slowly to finish; worth another address."""


@dataclass(frozen=True)
class UpdateInfo:
    version: str
    url: str
    download_url: str = ""
    installer_name: str = ""
    size: int = 0
    sha256: str = ""
    alternate_url: str = ""
    notes: str = ""
    mirror_url: str = ""


@dataclass(frozen=True)
class Release:
    version: str
    url: str
    published: str  # the day it was published, as YYYY-MM-DD, when known
    notes: str


# Release notes carry both languages: the Chinese, then a line with this marker, then the English. GitHub hides the
# marker; the app shows the half in its own language. Notes without the marker are shown whole.
ENGLISH_NOTES = "<!-- en -->"


def notes_in_language(markdown, english=None):
    """The part of bilingual release notes in the interface language (english=None asks i18n)."""
    text = markdown.replace("\r\n", "\n")
    marker = re.search(r"^[ \t]*" + re.escape(ENGLISH_NOTES) + r"[ \t]*$", text, re.M)
    if not marker:
        return text
    english = i18n.english() if english is None else english
    if english:
        return text[marker.end():]
    return re.sub(r"\n\s*(?:-{3,}|\*{3,}|_{3,})\s*$", "", text[:marker.start()].rstrip())  # the rule before the English


def plain_notes(markdown):
    """Release notes for a plain text box, in the interface language: Markdown marks are dropped, links keep
    their text."""
    lines = []
    for line in notes_in_language(markdown).split("\n"):
        line = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", line)
        line = re.sub(r"\*\*|__|`", "", line)
        heading = re.match(r"#{1,6}\s+(.*)", line)
        lines.append(heading[1] if heading else re.sub(r"^(\s*)[-*]\s+", r"\1· ", line))
    return "\n".join(lines).strip()


def version_key(value):
    """A sortable key: 1.4.0-beta.1 < 1.4.0-beta.2 < 1.4.0 < 1.4.1.

    The last two places rank a pre-release below its release, so that someone on a beta is offered the release.
    """
    core, _, suffix = value.strip().lstrip("vV").partition("-")
    numbers = []
    for part in core.split("."):
        match = re.match(r"\d+", part)
        if not match:
            break
        numbers.append(int(match.group(0)))
    pre = re.search(r"(\d+)\s*$", suffix)
    stage = (0, int(pre.group(1)) if pre else 0) if suffix else (1, 0)
    return tuple(numbers[:4] + [0] * (4 - len(numbers[:4]))) + stage


def _ssl_context():
    """Prefer certifi's CA bundle so frozen macOS .app builds always verify HTTPS certificates."""
    try:
        import certifi
        cafile = certifi.where()
        if cafile and Path(cafile).is_file():
            return ssl.create_default_context(cafile=cafile)
    except ImportError:
        pass
    return ssl.create_default_context()


def _open(url, accept, timeout, headers=None):
    request = Request(url, headers={"Accept": accept, "User-Agent": f"ClassicDrop/{__version__}", **(headers or {})})
    return urlopen(request, timeout=timeout, context=_ssl_context())


def _mirror_asset_url(repository, tag, name):
    if not repository or not tag or not name:
        return ""
    return f"{MIRROR_HOST}/{repository}/-/releases/download/{quote(tag, safe='')}/{quote(name, safe='')}"


def _cnb_release_url(repository, tag):
    return f"{MIRROR_HOST}/{repository}/-/releases/tag/{quote(tag, safe='')}"


def _cnb_tag(payload):
    tag = str(payload.get("tag_ref", "") or payload.get("tag_name", ""))
    return tag.removeprefix("refs/tags/")


def _match_installer(asset):
    name = str(asset.get("name", ""))
    if system.MAC:
        dmg = MAC_DMG.fullmatch(name)
        return bool(dmg and dmg.group(1) == mac_arch())
    return bool(INSTALLER.fullmatch(name))


def check_for_updates(current_version=__version__, repository=REPOSITORY, timeout=10):
    """The newest published release if it is newer than current_version, otherwise None."""
    try:
        with _open(f"https://api.github.com/repos/{repository}/releases/latest", "application/vnd.github+json", timeout) as reply:
            payload = json.load(reply)
        if not isinstance(payload, dict) or not _github_release_fields(payload):
            raise UpdateError(tr("GitHub 返回的更新记录无法识别。"))
        return _update_info(payload, current_version, repository)
    except (OSError, ValueError, UpdateError) as primary:
        diagnostics.log.info("GitHub 检查更新不可用，尝试 CNB 镜像：%s", primary)
        try:
            with _open(f"{MIRROR_HOST}/{repository}/-/releases/latest", CNB_WEB_ACCEPT, timeout) as reply:
                return _cnb_update_info(json.load(reply), current_version, repository)
        except Exception as secondary:
            diagnostics.log.info("CNB 镜像检查更新不可用：%s", secondary)
            raise primary


def _cnb_release_history(current_version, repository, timeout):
    with _open(f"{MIRROR_HOST}/{repository}/-/releases", CNB_WEB_ACCEPT, timeout) as reply:
        payload = json.load(reply)
    rows = payload.get("releases") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise UpdateError(tr("CNB 镜像返回的更新记录无法识别。"))
    published = sorted((r for r in rows if isinstance(r, dict) and not r.get("is_draft") and not r.get("draft")
                        and not r.get("is_prerelease") and not r.get("prerelease") and _cnb_tag(r)),
                       key=lambda r: version_key(_cnb_tag(r)), reverse=True)
    releases = tuple(Release(_cnb_tag(r), _cnb_release_url(repository, _cnb_tag(r)),
                             str(r.get("published_at") or "")[:10], plain_notes(str(r.get("body") or "")))
                     for r in published)
    return releases, (_cnb_update_info(published[0], current_version, repository) if published else None)


def release_history(current_version=__version__, repository=REPOSITORY, timeout=10):
    """Published releases, newest first, and the update the newest offers over current_version, if any."""
    try:
        with _open(f"https://api.github.com/repos/{repository}/releases?per_page=30", "application/vnd.github+json", timeout) as reply:
            payload = json.load(reply)
        if not isinstance(payload, list):
            raise UpdateError(tr("GitHub 返回的更新记录无法识别。"))
        rows = [r for r in payload if isinstance(r, dict) and _github_release_fields(r)]
        if payload and not rows:
            raise UpdateError(tr("GitHub 返回的更新记录无法识别。"))
        published = sorted((r for r in rows if not r.get("draft") and not r.get("prerelease")),
                           key=lambda r: version_key(r["tag_name"]), reverse=True)
        releases = tuple(Release(r["tag_name"], r["html_url"], str(r.get("published_at") or "")[:10],
                                 plain_notes(str(r.get("body") or ""))) for r in published)
        return releases, (_update_info(published[0], current_version, repository) if published else None)
    except (OSError, ValueError, UpdateError) as primary:
        diagnostics.log.info("GitHub 读取更新记录不可用，尝试 CNB 镜像：%s", primary)
        try:
            return _cnb_release_history(current_version, repository, timeout)
        except Exception as secondary:
            diagnostics.log.info("CNB 镜像读取更新记录不可用：%s", secondary)
            raise primary


def _github_release_fields(payload):
    tag, url = payload.get("tag_name"), payload.get("html_url")
    return (isinstance(tag, str) and re.match(r"[vV]?\d", tag)
            and isinstance(url, str) and url.startswith("https://github.com/"))


def _update_info(payload, current_version, repository=REPOSITORY):
    if not isinstance(payload, dict) or payload.get("draft") or payload.get("prerelease"):
        return None
    tag, url = str(payload.get("tag_name", "")), str(payload.get("html_url", ""))
    if not tag or not url.startswith("https://github.com/") or version_key(tag) <= version_key(current_version):
        return None
    assets = payload.get("assets")
    if assets is not None and (not isinstance(assets, list) or any(not isinstance(a, dict) for a in assets)):
        raise UpdateError(tr("GitHub 返回的更新记录无法识别。"))
    installer = next((asset for asset in assets or [] if _match_installer(asset)), {})
    digest = str(installer.get("digest", "") or "")
    # Without GitHub's own checksum there is nothing to verify the download against, so only the page is offered.
    if not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest) or not str(
            installer.get("browser_download_url", "")).startswith("https://"):
        installer = {}
    name = installer.get("name", "")
    mirror_url = _mirror_asset_url(repository, tag, name) if installer else ""
    size = installer.get("size", 0)
    if type(size) is not int or size < 0:
        raise UpdateError(tr("GitHub 返回的更新记录无法识别。"))
    return UpdateInfo(tag, url, installer.get("browser_download_url", ""), name,
                      size, digest.removeprefix("sha256:").lower() if installer else "",
                      installer.get("url", ""), str(payload.get("body", "") or ""), mirror_url)


def _cnb_update_info(payload, current_version, repository=REPOSITORY):
    if (not isinstance(payload, dict) or payload.get("is_draft") or payload.get("draft")
            or payload.get("is_prerelease") or payload.get("prerelease")):
        return None
    tag = _cnb_tag(payload)
    if not tag or version_key(tag) <= version_key(current_version):
        return None
    installer = next((asset for asset in payload.get("assets") or [] if _match_installer(asset)), {})
    algo = str(installer.get("hash_algo", "") or "").lower()
    digest = str(installer.get("hash_value", "") or "")
    path = str(installer.get("path", "") or "")
    prefix = f"/{repository}/-/releases/download/"
    if algo != "sha256" or not re.fullmatch(r"[0-9a-fA-F]{64}", digest) or not path.startswith(prefix) or ".." in path:
        installer = {}
    name = str(installer.get("name", "")) if installer else ""
    download_url = MIRROR_HOST + path if installer else ""
    size = int(installer.get("size_in_byte", 0) or installer.get("size", 0) or 0) if installer else 0
    github_fallback = (f"https://github.com/{repository}/releases/download/{quote(tag, safe='')}/{quote(name, safe='')}"
                       if installer else "")
    return UpdateInfo(tag, _cnb_release_url(repository, tag), download_url, name, size,
                      digest.lower() if installer else "", "", str(payload.get("body", "") or ""), github_fallback)


def _retryable(error):
    if isinstance(error, HTTPError):
        return error.code == 429 or error.code >= 500
    return isinstance(error, (URLError, TimeoutError, ConnectionError, _IncompleteDownload, _StalledDownload))


def _resumed_from(reply, offset):
    """True when the server answered a Range request with the rest of the file from offset."""
    if not offset or getattr(reply, "status", 200) != 206:
        return False
    match = re.match(r"bytes\s+(\d+)-", str(reply.headers.get("Content-Range", "") or ""))
    return bool(match and int(match.group(1)) == offset)


def _fetch(info, url, temporary, progress):
    """Download url into temporary, continuing a partial file when the server supports it.

    Every address serves the same file, so what one address delivered is kept for the next; the SHA-256 over
    the whole file at the end decides whether it is used.
    """
    offset = temporary.stat().st_size if temporary.is_file() else 0
    if info.size and offset >= info.size:
        offset = 0
    headers = {"Range": f"bytes={offset}-"} if offset else None
    with _open(url, "application/octet-stream", DOWNLOAD_TIMEOUT, headers) as reply:
        if offset and not _resumed_from(reply, offset):
            offset = 0  # the server sent the whole file again
        total = info.size or (offset + int(reply.headers.get("Content-Length", 0) or 0))
        downloaded = offset
        if offset:
            diagnostics.log.info("从 %.1f MB 处继续下载。", offset / 2**20)
        window_start, window_bytes = time.monotonic(), 0
        read = getattr(reply, "read1", reply.read)  # read1 returns what has arrived instead of waiting for 1 MB
        with temporary.open("ab" if offset else "wb") as output:
            while chunk := read(1024 * 1024):
                output.write(chunk)
                downloaded += len(chunk)
                window_bytes += len(chunk)
                if progress:
                    progress(downloaded, total)
                now = time.monotonic()
                if now - window_start >= STALL_SECONDS:
                    if window_bytes < STALL_BYTES:
                        raise _StalledDownload(f"{window_bytes} B in {now - window_start:.0f} s")
                    window_start, window_bytes = now, 0
    if info.size and downloaded != info.size:
        raise _IncompleteDownload(f"{downloaded}/{info.size}")
    digest = hashlib.sha256()
    with temporary.open("rb") as written:
        while block := written.read(1024 * 1024):
            digest.update(block)
    if digest.hexdigest() != info.sha256.lower():
        if offset:  # the joined pieces are wrong; start over rather than give up
            temporary.unlink(missing_ok=True)
            raise _IncompleteDownload(tr("续传后校验失败，重新下载"))
        raise UpdateError(tr("更新包校验失败，已阻止安装。"))


def download_update(info, destination, progress=None):
    """Download the installer to destination, checking its size and SHA-256. Falls back to mirror/alternate URLs."""
    if not info.download_url:
        raise UpdateError(tr("该版本没有可自动安装的") + (tr(" macOS 更新包。") if system.MAC else tr(" Windows 安装包。")))
    if not info.sha256:
        raise UpdateError(tr("该版本缺少安装包校验信息，请前往发布页手动下载。"))
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(".download")
    if info.mirror_url:
        # Try primary once, then switch to mirror immediately so blocked networks do not wait through 3 retries.
        urls = [info.download_url, info.mirror_url, *([info.alternate_url] if info.alternate_url else []), info.mirror_url]
    else:
        urls = [info.download_url, info.download_url, *([info.alternate_url] if info.alternate_url else []), info.download_url]
    temporary.unlink(missing_ok=True)  # a leftover from an earlier run is not trusted to resume from
    try:
        return _download_from(info, urls, destination, temporary, progress)
    finally:
        temporary.unlink(missing_ok=True)


def _download_from(info, urls, destination, temporary, progress):
    last = None
    unavailable = set()
    attempted = 0
    for url in urls:
        if url in unavailable:
            continue
        if attempted:
            time.sleep(2)
        attempted += 1
        try:
            _fetch(info, url, temporary, progress)
            os.replace(temporary, destination)
            if url == info.mirror_url:
                diagnostics.log.info("已通过备用镜像完成更新包下载：%s", info.installer_name or info.version)
            return destination
        except UpdateError:
            raise
        except Exception as exc:
            # A brand-new release may still be syncing to the mirror; skip a 404 mirror instead of aborting.
            if isinstance(exc, HTTPError) and (exc.code == 403 or (url == info.mirror_url and exc.code == 404)):
                diagnostics.log.info("更新下载地址不可用（HTTP %d），继续尝试其他地址。", exc.code)
                unavailable.add(url)
                if last is None:
                    last = exc
                continue
            if not _retryable(exc):
                raise UpdateError(tr("下载失败：{value}", value=diagnostics.friendly_error(exc))) from exc
            if isinstance(exc, _StalledDownload):
                diagnostics.log.info("下载更新卡住（%s），将换一个地址继续。", exc)
            else:
                diagnostics.log.info("下载更新失败（%s），将尝试下一个地址。", exc)
            last = exc
    if isinstance(last, _StalledDownload):
        raise UpdateError(tr("更新包下载速度过慢，请稍后重试，或前往发布页手动下载。")) from last
    if isinstance(last, _IncompleteDownload):
        raise UpdateError(tr("更新包下载不完整，请重试。")) from last
    raise UpdateError(tr("下载失败：{value}", value=diagnostics.friendly_error(last)))
