# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Hatchling custom metadata hook: rewrite relative README links for PyPI.

Leaves README.md clean with relative paths for GitHub PR previews while
rewriting relative image paths (`docs/assets/...`) to tag-pinned raw GitHub
URLs and relative doc links (`docs/...`, `examples/...`, `CONTRIBUTING.md`)
to tag-pinned GitHub blob URLs inside the built sdist PKG-INFO and wheel
METADATA. Pure stdlib + hatchling only (zero third-party build plugins).
"""
from __future__ import annotations

import pathlib
import re

from hatchling.metadata.plugin.interface import MetadataHookInterface

REPO = "moutasemalakkad/context-lift"

_ASSET_ATTR_RE = re.compile(
    r"""(?P<prefix>(?:src|srcset)=["'])(?P<path>docs/assets/[^"'?#\s]+)(?P<suffix>["'])"""
)
_ASSET_MD_RE = re.compile(
    r"""(?P<prefix>!\[[^\]]*\]\()(?P<path>docs/assets/[^)\s]+)(?P<suffix>\))"""
)
_LINK_HREF_RE = re.compile(
    r"""(?P<prefix>href=["'])(?P<path>(?:docs/|examples/|CONTRIBUTING\.md|SECURITY\.md|CHANGELOG\.md|LICENSE)[^"'\s]*)(?P<suffix>["'])"""
)
_LINK_MD_RE = re.compile(
    r"""(?P<prefix>(?<!\!)\[[^\]]+\]\()(?P<path>(?:docs/|examples/|CONTRIBUTING\.md|SECURITY\.md|CHANGELOG\.md|LICENSE)[^)\s]*)(?P<suffix>\))"""
)


def rewrite_readme_for_pypi(text: str, version: str, repo: str = REPO) -> str:
    """Rewrite relative asset and documentation links in README.md for PyPI."""
    tag = f"v{version.lstrip('v')}"
    raw_base = f"https://raw.githubusercontent.com/{repo}/{tag}/"
    blob_base = f"https://github.com/{repo}/blob/{tag}/"

    out = _ASSET_ATTR_RE.sub(
        lambda m: f"{m.group('prefix')}{raw_base}{m.group('path')}{m.group('suffix')}",
        text,
    )
    out = _ASSET_MD_RE.sub(
        lambda m: f"{m.group('prefix')}{raw_base}{m.group('path')}{m.group('suffix')}",
        out,
    )
    out = _LINK_HREF_RE.sub(
        lambda m: f"{m.group('prefix')}{blob_base}{m.group('path')}{m.group('suffix')}",
        out,
    )
    out = _LINK_MD_RE.sub(
        lambda m: f"{m.group('prefix')}{blob_base}{m.group('path')}{m.group('suffix')}",
        out,
    )
    return out


class CustomMetadataHook(MetadataHookInterface):
    def update(self, metadata: dict) -> None:
        readme_path = pathlib.Path(self.root) / "README.md"
        version = str(metadata.get("version") or "0.0.0")
        raw = readme_path.read_text(encoding="utf-8")
        metadata["readme"] = {
            "content-type": "text/markdown",
            "text": rewrite_readme_for_pypi(raw, version),
        }
