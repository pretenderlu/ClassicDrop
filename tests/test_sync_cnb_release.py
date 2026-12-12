"""No network: exercise the release synchronizer through mocked GitHub/CNB endpoints."""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools import sync_cnb_release as sync


GH = "pretenderlu/ClassicDrop"
CNB = "pretenderlu/ClassicDrop"
TAG = "v1.0.0"
FILE = "ClassicDropSetup-v1.0.0.exe"
ORIGINAL = b"correct"
DIFFERENT = b"corrupt"


def sha(data):
    return hashlib.sha256(data).hexdigest()


class MirrorService:
    def __init__(self, *, latest=TAG, existing=None, digest=True, broken_upload=False, prerelease=False):
        self.latest = latest
        self.gh_asset = {"name": FILE, "size": len(ORIGINAL), "url": "https://api.github.com/assets/1"}
        if digest:
            self.gh_asset["digest"] = "sha256:" + sha(ORIGINAL)
        self.gh_release = {"tag_name": TAG, "assets": [self.gh_asset], "prerelease": prerelease, "draft": False}
        self.release = None if existing is None else {
            "id": "mirror", "tag_name": TAG, "draft": False, "assets": [self.mirror_asset(existing)],
        }
        self.events = []
        self.broken_upload = broken_upload
        self.uploaded = None
        self.latest_reply = None

    @staticmethod
    def mirror_asset(data):
        return {"name": FILE, "size": len(data), "hash_algo": "sha256", "hash_value": sha(data)}

    def request(self, method, url, *, headers, payload=None, allow_404=False):
        if method == "GET" and url.startswith("https://api.github.com/repos/"):
            if url.endswith("/latest"):
                self.events.append(("github-latest", self.latest))
                if self.latest is None:
                    if not allow_404:
                        raise AssertionError("Latest 404 was not allowed")
                    return 404, None
                return 200, deepcopy(self.latest_reply or {**self.gh_release, "tag_name": self.latest})
            if url.endswith(f"/tags/{TAG}"):
                return 200, deepcopy(self.gh_release)
        if method == "GET" and url.endswith(f"/tags/{TAG}"):
            self.events.append(("cnb-read", self.release is not None))
            if self.release is None and allow_404:
                return 404, None
            return 200, deepcopy(self.release)
        if method == "POST" and url.endswith("/-/releases"):
            self.events.append(("create", payload.copy()))
            self.release = {"id": "mirror", "assets": [], **payload}
            return 201, deepcopy(self.release)
        if method == "POST" and url.endswith("/asset-upload-url"):
            self.events.append(("upload-ticket", payload.copy()))
            return 200, {"upload_url": "https://upload.invalid/1", "verify_url": "/verify"}
        if method == "POST" and url.endswith("/verify"):
            if not self.broken_upload:
                self.release["assets"] = [self.mirror_asset(self.uploaded)]
            self.events.append(("upload-confirmed", True))
            return 200, None
        if method == "PATCH" and url.endswith("/-/releases/mirror"):
            self.events.append(("publish", payload.copy()))
            self.release.update(payload)
            return 200, None
        raise AssertionError((method, url))

    def curl(self, args, config):
        url = json.loads(config[0].split(" = ", 1)[1])
        if args[:2] == ["-L", "-o"] and url == self.gh_asset["url"]:
            self.events.append(("download", url))
            Path(args[2]).write_bytes(ORIGINAL)
        elif args[:3] == ["-X", "PUT", "-T"] and url == "https://upload.invalid/1":
            self.uploaded = Path(args[3]).read_bytes()
        else:
            raise AssertionError((args, url))

    def run(self, **kwargs):
        with patch.object(sync, "_json_request", side_effect=self.request), patch.object(sync, "_run_curl", side_effect=self.curl):
            sync.sync_release(GH, "", CNB, "test-token", tag=TAG, **kwargs)


class MirrorSyncTests(unittest.TestCase):
    def test_same_size_but_wrong_digest_is_replaced_and_old_tag_not_promoted(self):
        mirror = MirrorService(latest="v2.0.0", existing=DIFFERENT)
        mirror.run()
        self.assertEqual(mirror.uploaded, ORIGINAL)
        self.assertEqual(mirror.release["assets"][0]["hash_value"], sha(ORIGINAL))
        self.assertNotIn("make_latest", mirror.events[-1][1])

    def test_new_latest_stays_draft_until_confirmation_and_readback(self):
        mirror = MirrorService()
        mirror.run()
        event_names = [event for event, _ in mirror.events]
        self.assertEqual(event_names, ["cnb-read", "create", "download", "upload-ticket", "upload-confirmed",
                                       "cnb-read", "github-latest", "publish"])
        self.assertTrue(mirror.events[1][1]["draft"])
        self.assertEqual(mirror.events[1][1]["make_latest"], "false")
        self.assertEqual(mirror.events[-1][1]["make_latest"], "true")
        self.assertFalse(mirror.release["draft"])

    def test_matching_hash_skips_transfer_even_when_legacy_source_has_no_digest(self):
        for digest in (True, False):
            with self.subTest(digest=digest):
                mirror = MirrorService(digest=digest, existing=ORIGINAL)
                mirror.run()
                self.assertEqual("download" in [event for event, _ in mirror.events], not digest)
                self.assertIsNone(mirror.uploaded)

    def test_bad_readback_or_empty_source_never_publishes(self):
        mirror = MirrorService(existing=DIFFERENT, broken_upload=True)
        with self.assertRaisesRegex(RuntimeError, "verification failed"):
            mirror.run()
        self.assertNotIn("publish", [event for event, _ in mirror.events])

        mirror = MirrorService()
        mirror.gh_release["assets"] = []
        with self.assertRaisesRegex(RuntimeError, "no uploaded assets"):
            mirror.run()
        self.assertEqual(mirror.events, [])

    def test_upstream_change_after_upload_does_not_promote_wrong_assets(self):
        mirror = MirrorService()
        mirror.latest_reply = deepcopy(mirror.gh_release)
        mirror.latest_reply["assets"][0]["digest"] = "sha256:" + sha(DIFFERENT)
        with self.assertRaisesRegex(RuntimeError, "assets.*changed"):
            mirror.run()
        self.assertTrue(mirror.release["draft"])
        self.assertNotIn("publish", [event for event, _ in mirror.events])

    def test_archived_or_prerelease_draft_is_published_without_becoming_latest(self):
        for latest, prerelease in [(None, False), ("v2.0.0", False), (TAG, True)]:
            with self.subTest(latest=latest, prerelease=prerelease):
                mirror = MirrorService(latest=latest, prerelease=prerelease)
                mirror.run()
                self.assertEqual(mirror.events[-1][1]["make_latest"], "false")
                self.assertFalse(mirror.release["draft"])
