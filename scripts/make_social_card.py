# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Render docs/assets/social-card.png and stamp its source SHA-256 into a PNG tEXt chunk.

    python scripts/make_social_card.py            # or: make social-card

Embedding the SHA-256 of (results-dark.svg, social-card.html) directly inside
the PNG metadata lets tests/test_results_chart.py fail deterministically if
results.json or the chart changes without regenerating social-card.png, without
relying on git checkout mtimes.
"""
from __future__ import annotations

import argparse
import hashlib
import pathlib
import struct
import subprocess
import sys
import zlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
ASSETS = ROOT / "docs" / "assets"
CARD_HTML = ASSETS / "social-card.html"
CHART_DARK = ASSETS / "results-dark.svg"
CARD_PNG = ASSETS / "social-card.png"
DEFAULT_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
STAMP_KEYWORD = b"contextlift-source-sha256"
PNG_SIG = b"\x89PNG\r\n\x1a\n"


def source_digest() -> str:
    """Deterministic SHA-256 over the exact files rendered into social-card.png."""
    h = hashlib.sha256()
    for path in (CHART_DARK, CARD_HTML):
        h.update(path.name.encode("utf-8") + b"\x00")
        h.update(path.read_bytes() + b"\x00")
    return h.hexdigest()


def _make_text_chunk(keyword: bytes, value: bytes) -> bytes:
    payload = keyword + b"\x00" + value
    crc = zlib.crc32(b"tEXt" + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + b"tEXt" + payload + struct.pack(">I", crc)


def read_stamp(png_bytes: bytes) -> str | None:
    """Return the stamped source SHA-256 from a PNG's tEXt chunks, or None."""
    if png_bytes[:8] != PNG_SIG:
        return None
    pos = 8
    n = len(png_bytes)
    while pos + 12 <= n:
        length = struct.unpack(">I", png_bytes[pos:pos + 4])[0]
        ctype = png_bytes[pos + 4:pos + 8]
        data = png_bytes[pos + 8:pos + 8 + length]
        pos += 12 + length
        if ctype == b"tEXt" and b"\x00" in data:
            key, val = data.split(b"\x00", 1)
            if key == STAMP_KEYWORD:
                return val.decode("ascii", errors="replace")
    return None


def stamp_png(path: pathlib.Path, digest: str) -> None:
    """Insert or replace the source-digest tEXt chunk immediately before IEND."""
    raw = path.read_bytes()
    if raw[:8] != PNG_SIG:
        raise ValueError(f"{path} is not a valid PNG")
    chunks: list[bytes] = [PNG_SIG]
    pos = 8
    n = len(raw)
    text_chunk = _make_text_chunk(STAMP_KEYWORD, digest.encode("ascii"))
    inserted = False
    while pos + 12 <= n:
        length = struct.unpack(">I", raw[pos:pos + 4])[0]
        ctype = raw[pos + 4:pos + 8]
        chunk_end = pos + 12 + length
        chunk = raw[pos:chunk_end]
        pos = chunk_end
        if ctype == b"tEXt":
            data = chunk[8:8 + length]
            if data.startswith(STAMP_KEYWORD + b"\x00"):
                continue
        if ctype == b"IEND" and not inserted:
            chunks.append(text_chunk)
            inserted = True
        chunks.append(chunk)
    if not inserted:
        raise ValueError(f"{path} has no IEND chunk")
    path.write_bytes(b"".join(chunks))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chrome", default=DEFAULT_CHROME)
    args = parser.parse_args(argv)

    chrome = pathlib.Path(args.chrome)
    if not chrome.exists():
        print(f"Chrome not found at {chrome}; pass --chrome /path/to/chrome",
              file=sys.stderr)
        return 1

    cmd = [
        str(chrome),
        "--headless",
        "--disable-gpu",
        "--hide-scrollbars",
        f"--screenshot={CARD_PNG}",
        "--window-size=1280,640",
        f"file://{CARD_HTML}",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not CARD_PNG.is_file():
        if res.stderr:
            print(res.stderr, file=sys.stderr)
        return res.returncode or 1

    digest = source_digest()
    stamp_png(CARD_PNG, digest)
    size_kb = CARD_PNG.stat().st_size / 1024.0
    print(f"wrote docs/assets/social-card.png ({size_kb:.1f} KB, sha256={digest[:12]})")
    print("upload it at https://github.com/moutasemalakkad/context-lift/settings -> Social preview")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
