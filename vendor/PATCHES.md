# Local changes to the vendored iOpenPod engine

`vendor/iPodDB` and `vendor/device_registry` are copied from
[iOpenPod](https://github.com/TheRealSavi/iOpenPod) at commit
`5e48bd7b6ea0903a1ffc5f7a44c02bacac5496d0` (2026-11-21), GPL-3.0-or-later.
`device_registry` is unmodified. In `iPodDB` the thirteen files below were changed
by the ClassicDrop project; each says so in its first line. Every other file is
identical to upstream.

To check: `diff -rq <iOpenPod>/src/iPodDB vendor/iPodDB` lists exactly these
files (ignore `__pycache__`).

## 1. HASHAB module in frozen builds

- Date and version: 2026-11-25, ClassicDrop 1.5.10.
- File: `iTunesDB/writer/signature.py`.
- Change: when `importlib.resources` cannot read `calcHashAB.wasm.b64`, load it
  from `sys._MEIPASS`. PyInstaller keeps data files beside the executable, not
  in the archive.
- Upstream: specific to our packaging, not proposed.

## 2. Covers that keep their aspect ratio

- Date and version: 2026-12-04, ClassicDrop 1.7.6.
- Files: `library/writing.py`, `library/_artwork_writing.py`,
  `library/_artwork_verification.py`, `library/artwork.py`,
  `ArtworkDB/ithmb_writer.py`.
- Change: `WriteTarget.preserve_artwork_aspect`. With it, a non-square cover is
  stored the way iTunes stores one: the MHNI record carries the visible width
  and height and the padding on each side, and the letterbox is white instead
  of black (`encode_ithmb` takes a `background`). Verification accepts that
  geometry for such a target, and reading recognizes symmetric padding.
- Upstream: not yet proposed. General enough to offer.

## 3. Damaged Sort 36 album index

- Date and version: 2026-12-06, ClassicDrop 1.9.1.
- File: `library/_album_index.py`.
- Change: an existing library whose Sort 36 album index is already invalid,
  usually left stale or truncated by an older third-party manager, no longer
  aborts the write. The index is rebuilt in the default album order and the
  write reports the warning `library.album_index`.
- Upstream: not yet proposed. General enough to offer.

## 4. Edge cases in libraries written by other tools

- Date and version: 2026-12-06, ClassicDrop 1.9.5.
- Artwork identities, `library/_artwork_writing.py` and
  `library/_artwork_verification.py`: identities come from `IdentityAllocator`,
  so an ArtworkDB whose `next_mhii_id` is 0, is already taken, or has reached
  `0xFFFFFFFF` gets free identities instead of failing.
- Photo library, `library/_photo_analysis.py` and `library/_photo_writing.py`:
  a Photo Database without a master album gets one, placed first; the photo
  identity counter stops at `0xFFFFFFFF` instead of raising.
- Podcasts, `library/_playlist_datasets.py`, `library/_reconcile.py` and
  `library/_podcast_writing.py`: a library without the podcast-aware dataset
  (type 3) gets one mirrored from dataset 2 when podcasts are written
  (`ensure_podcast_dataset`).
- Upstream: not yet proposed. General enough to offer.

## 5. Quadratic check in playlist verification

- Date and version: 2026-12-08, after ClassicDrop 2.0.1.
- File: `library/_playlist_verification.py`.
- Change: whether a playlist child was retained unchanged was decided by
  comparing it with every non-entry child of the baseline playlist, for every
  child. The baseline bytes are now gathered into a set once per playlist.
  The result is the same; on a 10,000-song library one save took 40.2 s
  instead of 45.6 s.
- Upstream: worth proposing; it changes nothing but the cost.

## Taking a newer upstream

1. Copy the new `src/iPodDB` and `src/device_registry` over `vendor/`.
2. Re-apply the five changes above, with their first-line notices.
3. Update the commit hash here and in `README.md`, and bring this file up to
   date for anything upstream has taken over.
4. Run the full test suite.
