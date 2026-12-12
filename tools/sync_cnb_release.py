"""Sync a published GitHub Release and its assets to a CNB (cnb.cool) mirror repository.

Stdlib-only (plus system curl for streaming large binary transfers without holding them in memory).
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = "ClassicDrop-CNB-Sync/1.0"
CNB_ACCEPT = "application/vnd.cnb.api+json"


def _json_request(method, url, *, headers, payload=None, allow_404=False, timeout=60):
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req_headers = {"User-Agent": USER_AGENT, **headers}
    if body is not None:
        req_headers.setdefault("Content-Type", "application/json")
    for attempt in range(1, 4):
        req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw.decode("utf-8")) if raw else None
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            if allow_404 and exc.code == 404:
                return 404, None
            if exc.code >= 500 and attempt < 3:
                time.sleep(2 * attempt)
                continue
            raise RuntimeError(f"{method} {url} failed ({exc.code}): {detail[:400]}") from exc
        except urllib.error.URLError as exc:
            if attempt < 3:
                time.sleep(2 * attempt)
                continue
            raise RuntimeError(f"{method} {url} network error: {exc}") from exc
    raise RuntimeError(f"{method} {url} exhausted retries")


def _curl_escape(value):
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _run_curl(args, config_lines):
    config = "\n".join(config_lines) + "\n"
    proc = subprocess.run(
        ["curl", "-fsS", "--retry", "3", "--retry-delay", "3", "-K", "-", *args],
        input=config,
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"curl failed (exit {proc.returncode}): {err[:400]}")


def _sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fetch_github_release(gh_repo, gh_token, tag, *, allow_missing=False):
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"
    if tag and tag.lower() != "latest":
        path = f"tags/{urllib.parse.quote(tag, safe='')}"
    else:
        path = "latest"
    url = f"https://api.github.com/repos/{gh_repo}/releases/{path}"
    status, release = _json_request("GET", url, headers=headers, allow_404=allow_missing)
    if status == 404:
        return None
    if not isinstance(release, dict) or not release.get("tag_name"):
        raise RuntimeError(f"GitHub returned invalid release metadata for {path}.")
    if release.get("draft"):
        raise RuntimeError(f"GitHub release {release.get('tag_name')} is still a draft; refusing to sync.")
    return release


def download_github_asset(asset, gh_token, dest):
    config = [
        f"url = {_curl_escape(asset['url'])}",
        f"header = {_curl_escape('Accept: application/octet-stream')}",
        f"header = {_curl_escape('User-Agent: ' + USER_AGENT)}",
    ]
    if gh_token:
        config.append(f"header = {_curl_escape('Authorization: Bearer ' + gh_token)}")
    _run_curl(["-L", "-o", str(dest)], config)
    actual_size = dest.stat().st_size
    if actual_size != asset["size"]:
        raise RuntimeError(f"{asset['name']}: size mismatch ({actual_size} != {asset['size']})")
    actual_hash = _sha256(dest)
    expected_digest = _github_asset_hash(asset)
    if expected_digest and actual_hash != expected_digest:
        raise RuntimeError(f"{asset['name']}: SHA-256 verification failed after download")
    return actual_hash


def _github_asset_hash(asset):
    digest = str(asset.get("digest") or "").lower()
    if not digest:
        return ""  # older releases may require downloading once to obtain a trusted hash
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise RuntimeError(f"{asset['name']}: GitHub did not supply a valid SHA-256 digest")
    return digest.removeprefix("sha256:")


def _asset_map(release):
    """Index by name without letting missing/duplicate metadata stand in for a valid manifest."""
    rows = release.get("assets")
    if rows is None:
        return {}
    if not isinstance(rows, list) or any(not isinstance(asset, dict) for asset in rows):
        raise RuntimeError("Invalid release asset manifest.")
    result = {}
    for asset in rows:
        name = asset.get("name")
        if (not isinstance(name, str) or not name or name in (".", "..")
                or "/" in name or "\\" in name or name in result):
            raise RuntimeError(f"Invalid or duplicate release asset name: {name!r}")
        result[name] = asset
    return result


def _github_manifest(assets):
    return {name: (asset["size"], _github_asset_hash(asset), asset.get("id"), asset.get("updated_at"))
            for name, asset in assets.items()}


def _matches_cnb_asset(cnb_asset, size, sha256):
    return (cnb_asset is not None and bool(sha256)
            and cnb_asset.get("size", cnb_asset.get("size_in_byte")) == size
            and str(cnb_asset.get("hash_algo") or "").lower() == "sha256"
            and str(cnb_asset.get("hash_value") or "").lower() == sha256)


def _cnb_release_by_tag(cnb_api, cnb_repo, cnb_headers, tag, *, allow_missing=False):
    tag_quoted = urllib.parse.quote(tag, safe="")
    status, release = _json_request(
        "GET",
        f"{cnb_api}/{cnb_repo}/-/releases/tags/{tag_quoted}",
        headers=cnb_headers,
        allow_404=allow_missing,
    )
    if status == 404:
        return None
    if not isinstance(release, dict) or release.get("tag_name") != tag or not release.get("id"):
        raise RuntimeError(f"CNB returned invalid release metadata for {tag}.")
    return release


def ensure_cnb_release(cnb_api, cnb_repo, cnb_headers, gh_release):
    tag = gh_release["tag_name"]
    existing = _cnb_release_by_tag(cnb_api, cnb_repo, cnb_headers, tag, allow_missing=True)
    if existing is not None:
        return existing  # don't change its visible metadata or status before verifying the assets
    print(f"Creating CNB draft for {tag}...")
    _, created = _json_request(
        "POST",
        f"{cnb_api}/{cnb_repo}/-/releases",
        headers=cnb_headers,
        payload={
            "tag_name": tag,
            "target_commitish": gh_release.get("target_commitish") or "main",
            "name": gh_release.get("name") or tag,
            "body": gh_release.get("body") or "",
            "draft": True,
            "prerelease": bool(gh_release.get("prerelease")),
            "make_latest": "false",
        },
    )
    return created


def upload_cnb_asset(cnb_api, cnb_repo, cnb_headers, release_id, file_path, name):
    size = file_path.stat().st_size
    _, ticket = _json_request(
        "POST",
        f"{cnb_api}/{cnb_repo}/-/releases/{release_id}/asset-upload-url",
        headers=cnb_headers,
        payload={
            "asset_name": name,
            "size": size,
            "overwrite": True,
            "ttl": 0,
        },
    )
    upload_url = ticket["upload_url"]
    verify_url = ticket["verify_url"]
    if verify_url.startswith("/"):
        verify_url = cnb_api.rstrip("/") + verify_url

    # Upload directly to the pre-signed storage URL without sending CNB Bearer credentials.
    _run_curl(
        ["-X", "PUT", "-T", str(file_path)],
        [
            f"url = {_curl_escape(upload_url)}",
            f"header = {_curl_escape('Content-Type: application/octet-stream')}",
            'header = "Expect:"',
        ],
    )
    # Confirm upload so CNB attaches the file permanently to the release.
    _json_request("POST", verify_url, headers=cnb_headers, payload={})


def sync_release(gh_repo, gh_token, cnb_repo, cnb_token, *, cnb_api="https://api.cnb.cool", tag="", overwrite=False):
    cnb_headers = {"Authorization": f"Bearer {cnb_token}", "Accept": CNB_ACCEPT}
    gh_release = fetch_github_release(gh_repo, gh_token, tag)
    tag = gh_release["tag_name"]
    gh_assets = _asset_map(gh_release)
    if not gh_assets:
        raise RuntimeError(f"GitHub release {tag} has no uploaded assets; refusing to publish an empty mirror.")
    manifest = _github_manifest(gh_assets)
    expected = {name: record[:2] for name, record in manifest.items()}
    cnb_release = ensure_cnb_release(cnb_api, cnb_repo, cnb_headers, gh_release)
    release_id = cnb_release["id"]
    existing_assets = _asset_map(cnb_release)

    print(f"Syncing {len(gh_assets)} asset(s) for {tag} -> CNB release {release_id}")
    pending = []
    for name, asset in gh_assets.items():
        size, digest = expected[name]
        if not overwrite and _matches_cnb_asset(existing_assets.get(name), size, digest):
            print(f"  [skip] {name} (size and SHA-256 match)")
        else:
            pending.append(asset)

    def transfer_one(asset, tmp_dir):
        name = asset["name"]
        size = asset["size"]
        local_file = tmp_dir / name
        print(f"  [download] {name} ({size} bytes) from GitHub...", flush=True)
        try:
            digest = download_github_asset(asset, gh_token, local_file)
            if overwrite or not _matches_cnb_asset(existing_assets.get(name), size, digest):
                print(f"  [upload] {name} -> CNB...", flush=True)
                upload_cnb_asset(cnb_api, cnb_repo, cnb_headers, release_id, local_file, name)
                print(f"  [done] {name}", flush=True)
            return name, (size, digest)
        finally:
            local_file.unlink(missing_ok=True)

    with tempfile.TemporaryDirectory(prefix="cnb-sync-") as tmp:
        tmp_dir = Path(tmp)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(transfer_one, asset, tmp_dir) for asset in pending]
            for future in as_completed(futures):
                name, fingerprint = future.result()
                expected[name] = fingerprint

    final = _cnb_release_by_tag(cnb_api, cnb_repo, cnb_headers, tag)
    final_assets = _asset_map(final)
    mismatched = [name for name, (size, digest) in expected.items()
                  if not _matches_cnb_asset(final_assets.get(name), size, digest)]
    unexpected = sorted(final_assets.keys() - expected.keys())
    if final["id"] != release_id or mismatched or unexpected:
        raise RuntimeError(f"CNB verification failed for {tag}: missing/mismatched {mismatched}; unexpected {unexpected}.")

    prerelease = bool(gh_release.get("prerelease"))
    update = {"name": gh_release.get("name") or tag, "body": gh_release.get("body") or "",
              "draft": False, "prerelease": prerelease}
    # Ask GitHub immediately before promoting: an older tag (including a just-edited release)
    # must not take over Latest, nor should a release with assets modified during the sync.
    latest = None if prerelease else fetch_github_release(gh_repo, gh_token, "latest", allow_missing=True)
    if latest and not latest.get("prerelease") and latest["tag_name"] == tag:
        if _github_manifest(_asset_map(latest)) != manifest:
            raise RuntimeError(f"GitHub assets for {tag} changed during mirroring; rerun the sync.")
        update["make_latest"] = "true"
    elif prerelease or final.get("draft"):
        update["make_latest"] = "false"
    _json_request("PATCH", f"{cnb_api}/{cnb_repo}/-/releases/{release_id}", headers=cnb_headers, payload=update)

    print(f"CNB release {tag} ready with {len(final_assets)} verified asset(s):")
    for item in final_assets.values():
        url = item.get("browser_download_url") or item.get("url") or ""
        print(f"  - {item['name']} ({item.get('size')} bytes) {url}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", default="", help="GitHub release tag to sync (empty or 'latest' for latest)")
    parser.add_argument("--overwrite", action="store_true", help="Re-upload assets even if size and SHA-256 match on CNB")
    args = parser.parse_args(argv)

    cnb_token = os.environ.get("CNB_TOKEN", "").strip()
    if not cnb_token:
        raise SystemExit("CNB_TOKEN is not set.")
    gh_repo = os.environ.get("GITHUB_REPOSITORY", "pretenderlu/ClassicDrop").strip()
    cnb_repo = os.environ.get("CNB_REPO", "pretenderlu/ClassicDrop").strip()
    cnb_api = os.environ.get("CNB_API", "https://api.cnb.cool").strip().rstrip("/")
    gh_token = os.environ.get("GH_TOKEN", "").strip()

    sync_release(gh_repo, gh_token, cnb_repo, cnb_token, cnb_api=cnb_api, tag=args.tag.strip(), overwrite=args.overwrite)


if __name__ == "__main__":
    main()
