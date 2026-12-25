#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Build the multi-page static Docs & Showcase Site.

    python3 scripts/build_site.py --out _site

Pure stdlib only, zero external CDNs, strict HTML escaping. Compiles:
  - index.html (using frameless wordmark + verdicts SVGs and results.json)
  - All 9 user-facing docs/**/*.md pages into **/*.html
  - robots.txt, sitemap.xml, llms.txt, plus live showcase HTML & assets
"""
from __future__ import annotations

import argparse
import html
import json
import pathlib
import posixpath
import re
import shutil

ROOT = pathlib.Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
RESULTS_JSON = DOCS / "assets" / "results.json"
DEFAULT_OUT = DOCS / "site"
SITE_URL = "https://moutasemalakkad.github.io/context-lift"
REPO_URL = "https://github.com/moutasemalakkad/context-lift"

# Ordered sidebar navigation and pages to compile from docs/<rel_md> -> site/<rel_html>.
DOC_SECTIONS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "Start",
        (
            ("quickstart.md", "Quickstart"),
            ("how-it-works.md", "How it works"),
        ),
    ),
    (
        "Guides",
        (
            ("guides/ci.md", "CI setup"),
            ("guides/connect.md", "Warehouses, agents, and MCP"),
            ("guides/questions.md", "Building a gold set"),
            ("guides/extending.md", "Extending contextlift"),
        ),
    ),
    (
        "Reference",
        (
            ("reference/cli.md", "CLI reference"),
            ("reference/formats.md", "File formats"),
            ("security.md", "Security"),
        ),
    ),
)

ALL_PAGES: list[tuple[str, str]] = [
    (md, title) for _sec, items in DOC_SECTIONS for md, title in items
]
COMPILED_MD_SET: set[str] = {md for md, _ in ALL_PAGES}


def _md_to_html_rel(md_rel: str) -> str:
    return md_rel[:-3] + ".html"


def _root_prefix(html_rel: str) -> str:
    depth = len(pathlib.PurePosixPath(html_rel).parts) - 1
    return "../" * depth


def _signed(val: float) -> str:
    return f"+{val:.1f}" if val > 0 else f"{val:.1f}"


def _p_fmt(val: float) -> str:
    return "<0.0001" if val < 0.0001 else f"{val:.4f}"


def _slugify(text: str) -> str:
    clean = re.sub(r"`([^`]*)`", r"\1", text)
    slug = re.sub(r"[^a-z0-9]+", "-", clean.lower()).strip("-")
    return slug or "section"


def _resolve_href(raw_href: str, current_md: str) -> str:
    """Resolve a Markdown link target for the static site without breaking links."""
    href = raw_href.strip()
    low = href.lower()
    if low.startswith(("javascript:", "data:", "vbscript:")):
        return "#"
    if href.startswith(("http://", "https://", "mailto:", "#")):
        return href

    target, sep, frag = href.partition("#")
    frag_part = f"#{frag}" if sep else ""
    cur_dir = posixpath.dirname(current_md)
    # Path relative to repo root (`docs/...`)
    repo_rel = posixpath.normpath(posixpath.join("docs", cur_dir, target))

    if repo_rel.startswith("docs/"):
        doc_rel = repo_rel[len("docs/"):]
        if doc_rel in COMPILED_MD_SET:
            cur_html_dir = posixpath.dirname(_md_to_html_rel(current_md))
            rel_html = posixpath.relpath(_md_to_html_rel(doc_rel), cur_html_dir or ".")
            return rel_html + frag_part
        if doc_rel.startswith("assets/"):
            prefix = _root_prefix(_md_to_html_rel(current_md))
            return prefix + doc_rel + frag_part

    return f"{REPO_URL}/blob/main/{repo_rel}{frag_part}"


def _resolve_img(raw_src: str, current_md: str) -> str:
    src = raw_src.strip()
    low = src.lower()
    if low.startswith(("javascript:", "data:", "vbscript:")):
        return ""
    if src.startswith(("http://", "https://")):
        return src
    cur_dir = posixpath.dirname(current_md)
    repo_rel = posixpath.normpath(posixpath.join("docs", cur_dir, src))
    if repo_rel.startswith("docs/assets/"):
        asset_name = repo_rel[len("docs/"):]
        return _root_prefix(_md_to_html_rel(current_md)) + asset_name
    return f"{REPO_URL}/raw/main/{repo_rel}"


_INLINE_TOKEN_RE = re.compile(
    r"(`[^`\n]+`)"
    r"|(!\[[^\]]*\]\([^)]+\))"
    r"|(\[[^\]]+\]\([^)]+\))"
    r"|(\*\*[^*\n]+\*\*)"
    r"|(\*[^*\n]+\*)"
)


def _render_inline(text: str, current_md: str) -> str:
    out: list[str] = []
    pos = 0
    for m in _INLINE_TOKEN_RE.finditer(text):
        if m.start() > pos:
            out.append(html.escape(text[pos : m.start()]))
        tok = m.group(0)
        if tok.startswith("`"):
            out.append(f"<code>{html.escape(tok[1:-1])}</code>")
        elif tok.startswith("!["):
            im = re.match(r"^!\[([^\]]*)\]\(([^)]+)\)$", tok)
            if im:
                alt = html.escape(im.group(1), quote=True)
                src = html.escape(_resolve_img(im.group(2), current_md), quote=True)
                out.append(f'<img class="doc-img" src="{src}" alt="{alt}">')
            else:
                out.append(html.escape(tok))
        elif tok.startswith("["):
            lm = re.match(r"^\[([^\]]+)\]\(([^)]+)\)$", tok)
            if lm:
                label = _render_inline(lm.group(1), current_md)
                href = html.escape(_resolve_href(lm.group(2), current_md), quote=True)
                out.append(f'<a href="{href}">{label}</a>')
            else:
                out.append(html.escape(tok))
        elif tok.startswith("**"):
            out.append(f"<strong>{_render_inline(tok[2:-2], current_md)}</strong>")
        elif tok.startswith("*"):
            out.append(f"<em>{_render_inline(tok[1:-1], current_md)}</em>")
        pos = m.end()
    if pos < len(text):
        out.append(html.escape(text[pos:]))
    return "".join(out)


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _is_table_sep(line: str) -> bool:
    cells = _split_table_row(line)
    return bool(cells) and all(re.match(r"^:?-{2,}:?$", c) for c in cells)


def render_markdown(md_text: str, current_md: str) -> tuple[str, str]:
    """Compile Markdown to safe escaped HTML. Returns `(page_h1, html_body)`."""
    lines = md_text.splitlines()
    blocks: list[str] = []
    title = ""
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue

        # Fenced code block
        if stripped.startswith("```"):
            lang = stripped[3:].strip()
            i += 1
            code_lines: list[str] = []
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            cls = f' class="lang-{html.escape(lang, quote=True)}"' if lang else ""
            blocks.append(f"<pre><code{cls}>{html.escape(chr(10).join(code_lines))}</code></pre>")
            continue

        # Headings
        hm = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if hm:
            lvl = len(hm.group(1))
            raw_heading = hm.group(2).strip()
            if lvl == 1 and not title:
                title = re.sub(r"`([^`]*)`", r"\1", raw_heading)
            hid = _slugify(raw_heading)
            blocks.append(f'<h{lvl} id="{hid}">{_render_inline(raw_heading, current_md)}</h{lvl}>')
            i += 1
            continue

        # Pipe tables
        if "|" in stripped and i + 1 < n and _is_table_sep(lines[i + 1]):
            headers = _split_table_row(lines[i])
            i += 2
            body_rows: list[list[str]] = []
            while i < n and "|" in lines[i] and lines[i].strip():
                body_rows.append(_split_table_row(lines[i]))
                i += 1
            thead = "".join(f"<th>{_render_inline(h, current_md)}</th>" for h in headers)
            tbody_parts = []
            for row in body_rows:
                cells = "".join(f"<td>{_render_inline(c, current_md)}</td>" for c in row)
                tbody_parts.append(f"<tr>{cells}</tr>")
            blocks.append(
                f'<div class="table-wrap"><table><thead><tr>{thead}</tr></thead>'
                f'<tbody>{"".join(tbody_parts)}</tbody></table></div>'
            )
            continue

        # Unordered list
        if re.match(r"^\s*[-*]\s+", line):
            items: list[str] = []
            while i < n and re.match(r"^\s*[-*]\s+", lines[i]):
                item_lines = [re.sub(r"^\s*[-*]\s+", "", lines[i]).strip()]
                i += 1
                while i < n and lines[i].startswith("  ") and not re.match(r"^\s*[-*]\s+", lines[i]):
                    item_lines.append(lines[i].strip())
                    i += 1
                items.append(f"<li>{_render_inline(' '.join(item_lines), current_md)}</li>")
            blocks.append(f"<ul>{''.join(items)}</ul>")
            continue

        # Ordered list
        if re.match(r"^\s*\d+\.\s+", line):
            items = []
            while i < n and re.match(r"^\s*\d+\.\s+", lines[i]):
                item_lines = [re.sub(r"^\s*\d+\.\s+", "", lines[i]).strip()]
                i += 1
                while i < n and lines[i].startswith("   ") and not re.match(r"^\s*\d+\.\s+", lines[i]):
                    item_lines.append(lines[i].strip())
                    i += 1
                items.append(f"<li>{_render_inline(' '.join(item_lines), current_md)}</li>")
            blocks.append(f"<ol>{''.join(items)}</ol>")
            continue

        # Static disclosure tags (<details>, <summary>...</summary>, </details>)
        if stripped == "<details>":
            blocks.append("<details>")
            i += 1
            continue
        if stripped == "</details>":
            blocks.append("</details>")
            i += 1
            continue
        sm = re.match(r"^<summary>(.+)</summary>$", stripped)
        if sm:
            blocks.append(f"<summary>{_render_inline(sm.group(1), current_md)}</summary>")
            i += 1
            continue

        # Standalone image paragraph
        if re.match(r"^!\[[^\]]*\]\([^)]+\)$", stripped):
            blocks.append(f'<figure>{_render_inline(stripped, current_md)}</figure>')
            i += 1
            continue

        # Regular paragraph
        para: list[str] = []
        while i < n and lines[i].strip():
            s = lines[i].strip()
            if (
                s.startswith(("```", "#"))
                or s in ("<details>", "</details>")
                or re.match(r"^<summary>.+</summary>$", s)
                or re.match(r"^\s*[-*]\s+", lines[i])
                or re.match(r"^\s*\d+\.\s+", lines[i])
                or ("|" in s and i + 1 < n and _is_table_sep(lines[i + 1]))
            ):
                break
            para.append(s)
            i += 1
        if para:
            blocks.append(f"<p>{_render_inline(' '.join(para), current_md)}</p>")

    return title, "\n".join(blocks)


SHARED_CSS = """
    :root {
      --bg: #0d1117;
      --surface: #161b22;
      --border: #30363d;
      --border-soft: #21262d;
      --ink: #e6edf3;
      --muted: #9198a1;
      --green: #3fb950;
      --green-bg: rgba(63, 185, 80, 0.14);
      --red: #f85149;
      --red-bg: rgba(248, 81, 73, 0.14);
      --blue: #58a6ff;
      --code-bg: #161b22;
    }
    @media (prefers-color-scheme: light) {
      :root {
        --bg: #ffffff;
        --surface: #f6f8fa;
        --border: #d0d7de;
        --border-soft: #eaeef2;
        --ink: #1f2328;
        --muted: #59636e;
        --green: #1a7f37;
        --green-bg: rgba(26, 127, 55, 0.10);
        --red: #cf222e;
        --red-bg: rgba(207, 34, 46, 0.10);
        --blue: #0969da;
        --code-bg: #f6f8fa;
      }
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--ink);
      font: 15px/1.65 -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
    }
    a { color: var(--blue); text-decoration: none; }
    a:hover { text-decoration: underline; }
    code {
      background: var(--code-bg);
      border: 1px solid var(--border-soft);
      padding: 1px 5px;
      border-radius: 5px;
      font-size: 13px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }
    pre {
      margin: 16px 0;
      padding: 14px 16px;
      overflow-x: auto;
      background: var(--code-bg);
      border: 1px solid var(--border);
      border-radius: 8px;
      line-height: 1.5;
    }
    pre code {
      background: transparent;
      border: none;
      padding: 0;
      font-size: 13px;
    }
    .topbar {
      border-bottom: 1px solid var(--border-soft);
      padding: 14px 24px;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 14px;
      max-width: 1120px;
      margin: 0 auto;
    }
    .topbar-brand img { height: 28px; width: auto; display: block; }
    .nav-links { display: flex; flex-wrap: wrap; gap: 16px; font-size: 14px; }
    .nav-links a { color: var(--muted); }
    .nav-links a:hover, .nav-links a.active { color: var(--ink); text-decoration: none; }
    .table-wrap {
      overflow-x: auto;
      border: 1px solid var(--border);
      border-radius: 8px;
      margin: 16px 0;
    }
    table { width: 100%; border-collapse: collapse; font-size: 13.5px; }
    th, td {
      padding: 10px 13px;
      border-bottom: 1px solid var(--border-soft);
      text-align: left;
      vertical-align: top;
    }
    th {
      background: var(--surface);
      color: var(--muted);
      font-size: 11.5px;
      text-transform: uppercase;
      letter-spacing: 0.05em;
    }
    tr:last-child td { border-bottom: none; }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
    .num { white-space: nowrap; }
    .sub-meta { font-size: 11.5px; color: var(--muted); margin-top: 2px; }
    .badge {
      display: inline-block;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
      white-space: nowrap;
    }
    .badge-green { background: var(--green-bg); color: var(--green); }
    .badge-red { background: var(--red-bg); color: var(--red); }
    .badge-muted { background: var(--surface); color: var(--muted); }
    .doc-img, .card-img {
      width: 100%;
      height: auto;
      border-radius: 8px;
      border: 1px solid var(--border);
      display: block;
    }
    figure { margin: 20px 0; }
    details {
      margin: 20px 0;
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 12px 16px;
      background: var(--surface);
    }
    summary {
      cursor: pointer;
      font-weight: 600;
      color: var(--ink);
    }
    details[open] summary { margin-bottom: 12px; }
    footer {
      max-width: 1120px;
      margin: 56px auto 0;
      padding: 20px 24px 40px;
      border-top: 1px solid var(--border-soft);
      color: var(--muted);
      font-size: 13px;
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      gap: 12px;
    }
"""


def _topbar_html(prefix: str, active_section: str = "") -> str:
    def _cls(name: str) -> str:
        return ' class="active"' if active_section == name else ""

    return f"""  <header class="topbar">
    <a class="topbar-brand" href="{prefix}index.html" aria-label="contextlift home">
      <picture>
        <source media="(prefers-color-scheme: light)" srcset="{prefix}assets/wordmark-light.svg">
        <img src="{prefix}assets/wordmark-dark.svg" alt="contextlift">
      </picture>
    </a>
    <nav class="nav-links" aria-label="Primary">
      <a href="{prefix}quickstart.html"{_cls("quickstart")}>Quickstart</a>
      <a href="{prefix}how-it-works.html"{_cls("how-it-works")}>How it works</a>
      <a href="{prefix}guides/ci.html"{_cls("guides")}>Guides</a>
      <a href="{prefix}reference/cli.html"{_cls("reference")}>Reference</a>
      <a href="{prefix}how-it-works.html#results">Results</a>
      <a href="{prefix}security.html"{_cls("security")}>Security</a>
      <a href="{prefix}verdict.html">Live Verdict</a>
      <a href="{prefix}steward_review.html">Steward Pack</a>
      <a href="{REPO_URL}">GitHub</a>
    </nav>
  </header>"""


def _render_benchmark_rows(results: list[dict]) -> str:
    rows: list[str] = []
    for r in results:
        verdict = str(r.get("verdict") or "")
        cls = (
            "badge-green"
            if verdict == "REAL GAIN"
            else ("badge-red" if verdict == "REAL LOSS" else "badge-muted")
        )
        ci = r.get("lift_ci_points") or []
        ci_txt = f"[{_signed(ci[0])}, {_signed(ci[1])}]" if len(ci) == 2 else ""
        label = html.escape(str(r.get("label") or ""))
        source = html.escape(str(r.get("source") or "").split(" ")[0].split(":")[0])
        written_by = html.escape(str(r.get("written_by") or ""))
        note_text = str(
            r.get("boundary_note") or r.get("caveat") or r.get("direction_note") or ""
        ).strip()
        note_html = (
            f"<div class='sub-meta'>{html.escape(note_text)}</div>" if note_text else ""
        )
        rows.append(
            "<tr>"
            f"<td><strong>{label}</strong><div class='sub-meta'>source: <code>{source}</code> · {written_by}</div>{note_html}</td>"
            f"<td class='mono num'>{int(r.get('questions') or 0)}</td>"
            f"<td class='mono num'><strong>{_signed(float(r.get('lift_points') or 0.0))} pts</strong>"
            f"<div class='sub-meta'>{html.escape(ci_txt)}</div></td>"
            f"<td class='mono num'>p = {_p_fmt(float(r.get('mcnemar_p') or 1.0))}</td>"
            f"<td><span class='badge {cls}'>{html.escape(verdict)}</span></td>"
            "</tr>"
        )
    return "\n".join(rows)


def _render_index(results: list[dict]) -> str:
    json_ld = json.dumps(
        {
            "@context": "https://schema.org",
            "@type": "SoftwareSourceCode",
            "name": "contextlift",
            "description": (
                "GitHub-native Context CI for AI SQL agents, dbt semantic layers, "
                "and enterprise data warehouses. Measures business context accuracy "
                "against real SQL execution with paired McNemar tests and 95% Tango intervals."
            ),
            "codeRepository": REPO_URL,
            "url": SITE_URL + "/",
            "license": "https://www.apache.org/licenses/LICENSE-2.0",
            "programmingLanguage": "Python",
            "operatingSystem": "Cross-platform",
        },
        indent=2,
    )
    bench_rows = _render_benchmark_rows(results)
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>contextlift: CI for the context your SQL agent reads</title>
  <meta name="description" content="Rules, dbt metrics, semantic views, LookML: every change gets a verdict on real SQL before it merges.">
  <link rel="canonical" href="{SITE_URL}/">
  <meta property="og:type" content="website">
  <meta property="og:title" content="contextlift: CI for the context your SQL agent reads">
  <meta property="og:description" content="Lint cross-layer semantic conflicts, prove SQL lift on sealed holdouts, and serve certified context over MCP.">
  <meta property="og:url" content="{SITE_URL}/">
  <meta property="og:image" content="{SITE_URL}/assets/social-card.png">
  <meta name="twitter:card" content="summary_large_image">
  <meta name="twitter:title" content="contextlift: CI for the context your SQL agent reads">
  <meta name="twitter:description" content="Lint cross-layer conflicts, prove SQL lift on sealed holdouts, and serve certified context over MCP.">
  <meta name="twitter:image" content="{SITE_URL}/assets/social-card.png">
  <script type="application/ld+json">
{json_ld}
  </script>
  <style>
{SHARED_CSS}
    .wrap {{ max-width: 960px; margin: 0 auto; padding: 36px 24px 64px; }}
    .hero {{ text-align: center; margin: 12px 0 44px; }}
    .hero .wordmark {{ width: 340px; max-width: 90%; height: auto; display: block; margin: 0 auto 14px; }}
    .hero h1 {{ font-size: 26px; font-weight: 600; margin: 0 0 8px; letter-spacing: -0.3px; }}
    .hero p.lead {{ max-width: 640px; margin: 0 auto 24px; font-size: 16px; color: var(--muted); }}
    .verdicts-fig {{ margin: 28px 0 12px; }}
    .verdicts-fig img {{ width: 100%; height: auto; display: block; }}
    .verdicts-cap {{ font-size: 13px; color: var(--muted); margin: 0 0 24px; }}
    .cta-row {{ display: flex; flex-wrap: wrap; gap: 10px; justify-content: center; margin-bottom: 18px; }}
    .btn {{
      display: inline-block; padding: 9px 16px; border-radius: 6px; font-weight: 600; font-size: 14px;
      border: 1px solid var(--border); background: var(--surface); color: var(--ink);
    }}
    .btn-primary {{ background: #238636; border-color: #2ea043; color: #ffffff; }}
    .btn:hover {{ opacity: 0.92; text-decoration: none; }}
    .cmd-box {{
      display: inline-block; background: var(--surface); border: 1px solid var(--border);
      border-radius: 6px; padding: 8px 16px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 13.5px;
      color: var(--green);
    }}
    section {{ margin: 48px 0; }}
    h2 {{ font-size: 20px; margin: 0 0 8px; letter-spacing: -0.2px; }}
    p.sec-intro {{ color: var(--muted); margin: 0 0 18px; max-width: 720px; }}
    .grid-2 {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 18px; }}
    .artifact-card {{
      border-top: 1px solid var(--border);
      padding-top: 16px;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }}
    .artifact-card h3 {{ margin: 0; font-size: 16px; }}
    .artifact-card p {{ margin: 0; color: var(--muted); font-size: 13.5px; }}
  </style>
</head>
<body>
{_topbar_html("")}
  <main class="wrap">
    <div class="hero">
      <picture>
        <source media="(prefers-color-scheme: light)" srcset="assets/wordmark-light.svg">
        <img class="wordmark" src="assets/wordmark-dark.svg" alt="contextlift">
      </picture>
      <h1>CI for the context your SQL agent reads.</h1>
      <p class="lead">Rules, dbt metrics, semantic views, LookML: every change gets a verdict before it merges.</p>
      <div class="verdicts-fig">
        <picture>
          <source media="(prefers-color-scheme: light)" srcset="assets/verdicts-light.svg">
          <img src="assets/verdicts-dark.svg" alt="Three context changes, three verdicts: +23.1 REAL GAIN, +2.0 NOT PROVEN, -8.6 REAL LOSS.">
        </picture>
      </div>
      <p class="verdicts-cap">Some context helps. Some does nothing. Some makes your agent worse. Every row is pinned by a test to a committed run.</p>
      <div class="cta-row">
        <a class="btn btn-primary" href="quickstart.html">Read Quickstart</a>
        <a class="btn" href="verdict.html">Live Verdict Report</a>
        <a class="btn" href="steward_review.html">Live Steward Pack</a>
        <a class="btn" href="{REPO_URL}">GitHub</a>
      </div>
      <div class="cmd-box">uvx contextlift demo</div>
    </div>

    <section id="live-artifacts">
      <h2>Live interactive artifacts</h2>
      <p class="sec-intro">
        Generated from real CLI runs over an Enterprise Finance DuckDB warehouse. Open either report directly in your browser.
      </p>
      <div style="margin-bottom: 22px;">
        <img class="card-img" src="assets/pr-summary.png" alt="contextlift pr-summary pull request comment">
      </div>
      <div class="grid-2">
        <div class="artifact-card">
          <h3>Three-Band Verdict Bundle</h3>
          <p>Zero-JavaScript strict-CSP verdict report with held-out REAL GAIN headline, MIXED safety banner, HMAC-SHA256 integrity seal, and folded SQL diffs.</p>
          <img class="card-img" src="assets/verdict-bundle.png" alt="verdict.html preview">
          <div><a href="verdict.html">Inspect live verdict.html &rarr;</a></div>
        </div>
        <div class="artifact-card">
          <h3>Business Steward Review Pack</h3>
          <p>Offline HTML contract cards with plain-English filters, join date bases, and PII-masked currency previews for non-SQL business stewards.</p>
          <img class="card-img" src="assets/steward-review.png" alt="steward_review.html preview">
          <div><a href="steward_review.html">Inspect live steward_review.html &rarr;</a></div>
        </div>
      </div>
    </section>

    <section id="benchmarks">
      <h2>Every published result</h2>
      <p class="sec-intro">
        Generated straight from <code>docs/assets/results.json</code>. Intervals are per-question 95% paired Tango score intervals with exact McNemar p-values. See <a href="how-it-works.html#results">How it works: Results</a> for the full breakdown, boundary conditions, and retraction record.
      </p>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Context change</th>
              <th>Questions</th>
              <th>Lift, points (95% CI)</th>
              <th>McNemar p</th>
              <th>Verdict</th>
            </tr>
          </thead>
          <tbody>
            {bench_rows}
          </tbody>
        </table>
      </div>
    </section>
  </main>

  <footer>
    <div>Apache-2.0 · Zero core dependencies · Copyright 2026 Moutasem Akkad</div>
    <div>
      <a href="quickstart.html">Quickstart</a> ·
      <a href="reference/cli.html">CLI Reference</a> ·
      <a href="security.html">Security</a> ·
      <a href="llms.txt">llms.txt</a> ·
      <a href="{REPO_URL}">GitHub</a>
    </div>
  </footer>
</body>
</html>
"""


def _render_doc_page(md_rel: str, nav_title: str, page_idx: int) -> str:
    html_rel = _md_to_html_rel(md_rel)
    prefix = _root_prefix(html_rel)
    raw_md = (DOCS / md_rel).read_text(encoding="utf-8")
    h1_title, body_html = render_markdown(raw_md, md_rel)
    page_title = h1_title or nav_title

    if md_rel == "quickstart.md":
        active_top = "quickstart"
    elif md_rel == "how-it-works.md":
        active_top = "how-it-works"
    elif md_rel.startswith("guides/"):
        active_top = "guides"
    elif md_rel.startswith("reference/"):
        active_top = "reference"
    elif md_rel == "security.md":
        active_top = "security"
    else:
        active_top = ""

    sidebar_parts: list[str] = []
    for sec_name, items in DOC_SECTIONS:
        links = []
        for item_md, item_label in items:
            href = prefix + _md_to_html_rel(item_md)
            cls = ' class="current"' if item_md == md_rel else ""
            links.append(f'<li><a href="{href}"{cls}>{html.escape(item_label)}</a></li>')
        sidebar_parts.append(
            f'<div class="side-group"><div class="side-title">{html.escape(sec_name)}</div>'
            f'<ul>{"".join(links)}</ul></div>'
        )

    prev_link = ""
    if page_idx > 0:
        p_md, p_title = ALL_PAGES[page_idx - 1]
        prev_link = f'<a href="{prefix}{_md_to_html_rel(p_md)}">&larr; {html.escape(p_title)}</a>'
    next_link = ""
    if page_idx + 1 < len(ALL_PAGES):
        n_md, n_title = ALL_PAGES[page_idx + 1]
        next_link = f'<a href="{prefix}{_md_to_html_rel(n_md)}">{html.escape(n_title)} &rarr;</a>'

    canonical = f"{SITE_URL}/{html_rel}"
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(page_title)} · contextlift</title>
  <link rel="canonical" href="{canonical}">
  <style>
{SHARED_CSS}
    .doc-shell {{
      max-width: 1120px;
      margin: 0 auto;
      padding: 28px 24px 64px;
      display: grid;
      grid-template-columns: 220px minmax(0, 1fr);
      gap: 44px;
    }}
    @media (max-width: 820px) {{
      .doc-shell {{ grid-template-columns: 1fr; gap: 24px; }}
    }}
    .sidebar {{ font-size: 13.5px; }}
    .side-group {{ margin-bottom: 20px; }}
    .side-title {{
      font-size: 11px; font-weight: 700; text-transform: uppercase;
      letter-spacing: 0.08em; color: var(--muted); margin-bottom: 6px;
    }}
    .sidebar ul {{ list-style: none; margin: 0; padding: 0; }}
    .sidebar li {{ margin: 3px 0; }}
    .sidebar a {{
      display: block; padding: 4px 8px; border-radius: 5px; color: var(--muted);
    }}
    .sidebar a:hover {{ color: var(--ink); background: var(--surface); text-decoration: none; }}
    .sidebar a.current {{ color: var(--ink); font-weight: 600; background: var(--surface); }}
    article {{ min-width: 0; max-width: 760px; }}
    article h1 {{ font-size: 28px; margin: 0 0 14px; letter-spacing: -0.4px; line-height: 1.25; }}
    article h2 {{ font-size: 20px; margin: 32px 0 10px; padding-top: 14px; border-top: 1px solid var(--border-soft); }}
    article h3 {{ font-size: 16px; margin: 22px 0 8px; }}
    article p {{ margin: 0 0 14px; }}
    article ul, article ol {{ margin: 0 0 16px; padding-left: 22px; }}
    article li {{ margin: 5px 0; }}
    .pager {{
      margin-top: 40px; padding-top: 18px; border-top: 1px solid var(--border-soft);
      display: flex; justify-content: space-between; gap: 16px; font-size: 14px; font-weight: 600;
    }}
  </style>
</head>
<body>
{_topbar_html(prefix, active_top)}
  <div class="doc-shell">
    <aside class="sidebar" aria-label="Documentation">
      {"".join(sidebar_parts)}
    </aside>
    <article>
{body_html}
      <nav class="pager" aria-label="Page navigation">
        <div>{prev_link}</div>
        <div>{next_link}</div>
      </nav>
    </article>
  </div>
  <footer>
    <div>Apache-2.0 · Zero core dependencies · Copyright 2026 Moutasem Akkad</div>
    <div>
      <a href="{prefix}index.html">Home</a> ·
      <a href="{prefix}llms.txt">llms.txt</a> ·
      <a href="{REPO_URL}/blob/main/docs/{md_rel}">Edit on GitHub</a>
    </div>
  </footer>
</body>
</html>
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="Output directory for static site files")
    args = parser.parse_args(argv)

    out_dir = pathlib.Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    payload = json.loads(RESULTS_JSON.read_text(encoding="utf-8"))
    results = payload.get("results") or []

    (out_dir / "index.html").write_text(_render_index(results), encoding="utf-8")

    sitemap_urls = [
        f"{SITE_URL}/",
        f"{SITE_URL}/verdict.html",
        f"{SITE_URL}/steward_review.html",
        f"{SITE_URL}/llms.txt",
    ]
    for idx, (md_rel, nav_title) in enumerate(ALL_PAGES):
        html_rel = _md_to_html_rel(md_rel)
        dest = out_dir / html_rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(_render_doc_page(md_rel, nav_title, idx), encoding="utf-8")
        sitemap_urls.append(f"{SITE_URL}/{html_rel}")

    (out_dir / "robots.txt").write_text(
        f"User-agent: *\nAllow: /\nSitemap: {SITE_URL}/sitemap.xml\n",
        encoding="utf-8",
    )
    sitemap_entries = "\n".join(f"  <url><loc>{u}</loc></url>" for u in sitemap_urls)
    (out_dir / "sitemap.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{sitemap_entries}\n"
        "</urlset>\n",
        encoding="utf-8",
    )
    shutil.copyfile(ROOT / "llms.txt", out_dir / "llms.txt")
    if out_dir.resolve() != DEFAULT_OUT.resolve():
        for demo_file in ("verdict.html", "steward_review.html"):
            src = DEFAULT_OUT / demo_file
            if src.is_file():
                shutil.copyfile(src, out_dir / demo_file)
        assets_out = out_dir / "assets"
        assets_out.mkdir(parents=True, exist_ok=True)
        for asset_name in (
            "wordmark-dark.svg", "wordmark-light.svg",
            "verdicts-dark.svg", "verdicts-light.svg",
            "pr-summary.png", "verdict-bundle.png",
            "steward-review.png", "social-card.png",
            "demo.gif", "results.json",
        ):
            src = DOCS / "assets" / asset_name
            if src.is_file():
                shutil.copyfile(src, assets_out / asset_name)
    print(f"built static site in {out_dir} ({len(results)} benchmark rows, {len(ALL_PAGES)} doc pages)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
