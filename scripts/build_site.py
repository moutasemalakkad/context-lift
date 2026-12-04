# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Moutasem Akkad <moutasemalakkad@gmail.com>
"""Build the static GitHub Pages showcase site in docs/site/ directly from
docs/assets/results.json and llms.txt.

    python scripts/build_site.py
    python scripts/build_site.py --out _site

Zero external dependencies, zero third-party CDNs, strict escaped HTML, and
machine-readable SEO/GEO metadata (OpenGraph, Twitter cards, JSON-LD,
robots.txt, sitemap.xml, llms.txt).
"""
from __future__ import annotations

import argparse
import html
import json
import pathlib
import shutil

ROOT = pathlib.Path(__file__).resolve().parent.parent
RESULTS_JSON = ROOT / "docs" / "assets" / "results.json"
DEFAULT_OUT = ROOT / "docs" / "site"
SITE_URL = "https://moutasemalakkad.github.io/context-lift"
REPO_URL = "https://github.com/moutasemalakkad/context-lift"


def _signed(val: float) -> str:
    if val > 0:
        return f"+{val:.1f}"
    return f"{val:.1f}"


def _p_fmt(val: float) -> str:
    return "<0.0001" if val < 0.0001 else f"{val:.4f}"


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
        rows.append(
            "<tr>"
            f"<td><strong>{label}</strong><div class='sub-meta'>source: <code>{source}</code> · {written_by}</div></td>"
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
            "keywords": [
                "text-to-sql",
                "context engineering",
                "semantic layer",
                "dbt",
                "mcp server",
                "sql evaluation",
                "data engineering",
            ],
        },
        indent=2,
    )
    bench_rows = _render_benchmark_rows(results)
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>contextlift: Context CI for AI SQL Agents</title>
  <meta name="description" content="Prove whether business rules, dbt metrics, and semantic layers improve SQL execution. Zero-LLM Cross-Layer Conflict Radar, paired holdout evaluation, Steward review packs, and certified MCP runtime.">
  <link rel="canonical" href="{SITE_URL}/">
  <meta property="og:type" content="website">
  <meta property="og:title" content="contextlift: Context CI for AI SQL Agents">
  <meta property="og:description" content="Test business rules, dbt metrics, and semantic layers like code against real SQL execution before merging.">
  <meta property="og:url" content="{SITE_URL}/">
  <meta property="og:image" content="{SITE_URL}/assets/social-card.png">
  <meta name="twitter:card" content="summary_large_image">
  <meta name="twitter:title" content="contextlift: Context CI for AI SQL Agents">
  <meta name="twitter:description" content="Paired SQL execution diffs, Cross-Layer Conflict Radar, Steward sign-off packs, and certified MCP serving.">
  <meta name="twitter:image" content="{SITE_URL}/assets/social-card.png">
  <script type="application/ld+json">
{json_ld}
  </script>
  <style>
    :root {{
      --bg: #0b1120;
      --surface: #0d1117;
      --surface-2: #161b22;
      --border: #30363d;
      --ink: #f0f6fc;
      --muted: #9198a1;
      --green: #3fb950;
      --green-bg: rgba(63, 185, 80, 0.14);
      --red: #f85149;
      --red-bg: rgba(248, 81, 73, 0.14);
      --blue: #58a6ff;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      background: linear-gradient(180deg, #0b1120 0%, #0d1117 340px, #0d1117 100%);
      color: var(--ink);
      font: 15px/1.6 -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
    }}
    a {{ color: var(--blue); text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
    .wrap {{ max-width: 1020px; margin: 0 auto; padding: 28px 22px 72px; }}
    nav {{
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
      gap: 14px; padding-bottom: 20px; border-bottom: 1px solid #21262d; margin-bottom: 28px;
    }}
    .brand {{ font-size: 20px; font-weight: 700; color: var(--ink); letter-spacing: -0.4px; }}
    .brand span {{ color: var(--green); }}
    .nav-links {{ display: flex; flex-wrap: wrap; gap: 18px; font-size: 14px; }}
    .hero {{ text-align: center; margin-bottom: 36px; }}
    .hero img.banner {{ max-width: 100%; height: auto; border-radius: 14px; }}
    .hero p.lead {{
      max-width: 720px; margin: 16px auto 20px; font-size: 17px; color: #c9d1d9;
    }}
    .cta-row {{ display: flex; flex-wrap: wrap; gap: 12px; justify-content: center; margin-bottom: 24px; }}
    .btn {{
      display: inline-block; padding: 10px 18px; border-radius: 8px; font-weight: 600; font-size: 14px;
      border: 1px solid var(--border); background: var(--surface-2); color: var(--ink);
    }}
    .btn-primary {{ background: #238636; border-color: #2ea043; color: #ffffff; }}
    .btn:hover {{ opacity: 0.92; text-decoration: none; }}
    .cmd-box {{
      display: inline-block; background: #161b22; border: 1px solid var(--border);
      border-radius: 8px; padding: 9px 18px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 14px;
      color: var(--green);
    }}
    section {{ margin: 44px 0; }}
    h2 {{ font-size: 22px; margin: 0 0 10px; letter-spacing: -0.3px; }}
    p.sec-intro {{ color: var(--muted); margin: 0 0 18px; max-width: 760px; }}
    .card-img {{
      width: 100%; height: auto; border-radius: 12px; border: 1px solid var(--border);
      display: block;
    }}
    .grid-2 {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 18px; }}
    .artifact-card {{
      background: var(--surface-2); border: 1px solid var(--border); border-radius: 12px;
      padding: 18px; display: flex; flex-direction: column; gap: 12px;
    }}
    .artifact-card h3 {{ margin: 0; font-size: 16px; }}
    .artifact-card p {{ margin: 0; color: var(--muted); font-size: 13.5px; }}
    .table-wrap {{ overflow-x: auto; border: 1px solid var(--border); border-radius: 12px; background: var(--surface); }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13.5px; }}
    th, td {{ padding: 11px 14px; border-bottom: 1px solid #21262d; text-align: left; vertical-align: top; }}
    th {{ background: var(--surface-2); color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: 0.05em; }}
    tr:last-child td {{ border-bottom: none; }}
    .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }}
    .num {{ white-space: nowrap; }}
    .sub-meta {{ font-size: 11.5px; color: var(--muted); margin-top: 2px; }}
    code {{ background: #1f242c; padding: 1px 5px; border-radius: 4px; font-size: 12.5px; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }}
    .badge {{ display: inline-block; padding: 2px 9px; border-radius: 999px; font-size: 11.5px; font-weight: 700; white-space: nowrap; }}
    .badge-green {{ background: var(--green-bg); color: var(--green); border: 1px solid rgba(63, 185, 80, 0.35); }}
    .badge-red {{ background: var(--red-bg); color: var(--red); border: 1px solid rgba(248, 81, 73, 0.35); }}
    .badge-muted {{ background: rgba(139, 148, 158, 0.14); color: #8b949e; border: 1px solid rgba(139, 148, 158, 0.35); }}
    footer {{
      margin-top: 56px; padding-top: 20px; border-top: 1px solid #21262d;
      color: var(--muted); font-size: 13px; display: flex; flex-wrap: wrap; justify-content: space-between; gap: 12px;
    }}
  </style>
</head>
<body>
  <div class="wrap">
    <nav>
      <div class="brand">context<span>lift</span></div>
      <div class="nav-links">
        <a href="#live-artifacts">Live Artifacts</a>
        <a href="#benchmarks">What Context Works</a>
        <a href="#workflow">Pipeline</a>
        <a href="llms.txt">llms.txt</a>
        <a href="{REPO_URL}">GitHub</a>
      </div>
    </nav>

    <div class="hero">
      <img class="banner" src="assets/hero-dark.svg" alt="contextlift: Context CI for AI SQL agents">
      <p class="lead">
        GitHub-native Context CI for AI SQL agents, dbt semantic layers, and enterprise warehouses.
        Verify every rule edit against real SQL execution before it reaches production.
      </p>
      <div class="cta-row">
        <a class="btn btn-primary" href="{REPO_URL}">View on GitHub</a>
        <a class="btn" href="verdict.html">Open Live Verdict Report</a>
        <a class="btn" href="steward_review.html">Open Live Steward Pack</a>
      </div>
      <div class="cmd-box">uvx contextlift demo</div>
    </div>

    <section id="live-artifacts">
      <h2>Live interactive artifacts (built from real CLI output)</h2>
      <p class="sec-intro">
        Click into the real zero-JS strict-CSP verdict bundle and offline Business Steward review pack generated directly from an Enterprise Finance DuckDB warehouse.
      </p>
      <div style="margin-bottom: 18px;">
        <img class="card-img" src="assets/pr-summary.png" alt="contextlift pr-summary pull request comment">
      </div>
      <div class="grid-2">
        <div class="artifact-card">
          <h3>Three-Band Verdict Bundle</h3>
          <p>Held-out REAL GAIN headline, MIXED safety banner, non-leaking reserved regression breakdown, HMAC-SHA256 integrity seal card, and folded SQL diffs.</p>
          <img class="card-img" src="assets/verdict-bundle.png" alt="verdict.html screenshot">
          <div><a class="btn btn-primary" href="verdict.html">Inspect live verdict.html</a></div>
        </div>
        <div class="artifact-card">
          <h3>Business Steward Review Pack</h3>
          <p>Plain-English SQL contracts with FX and fiscal date-basis joins, non-inverted exclusions, and PII-masked 2-decimal currency previews for non-SQL reviewers.</p>
          <img class="card-img" src="assets/steward-review.png" alt="steward_review.html screenshot">
          <div><a class="btn btn-primary" href="steward_review.html">Inspect live steward_review.html</a></div>
        </div>
      </div>
    </section>

    <section id="benchmarks">
      <h2>What context works: living empirical benchmarks</h2>
      <p class="sec-intro">
        Generated straight from <code>docs/assets/results.json</code>. Every row names a committed run file and recomputes per-question 95% paired Tango intervals and exact McNemar p-values.
      </p>
      <div style="margin-bottom: 18px;">
        <img class="card-img" src="assets/results-dark.svg" alt="Diverging forest plot of measured contextlift runs">
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Experiment</th>
              <th>Questions</th>
              <th>Per-question lift (95% CI)</th>
              <th>McNemar p</th>
              <th>Ruling</th>
            </tr>
          </thead>
          <tbody>
            {bench_rows}
          </tbody>
        </table>
      </div>
    </section>

    <section id="workflow">
      <h2>Capabilities &amp; pipeline</h2>
      <p class="sec-intro">
        Pure Python stdlib core over SQLite, with optional extras for DuckDB, BigQuery, and beta PostgreSQL, Snowflake, and Databricks connectors plus local stdio-only <code>serve-mcp</code>.
      </p>
      <div style="margin-bottom: 18px;">
        <img class="card-img" src="assets/bento-dark.svg" alt="Six contextlift capabilities">
      </div>
      <img class="card-img" src="assets/workflow-dark.svg" alt="Context CI pipeline">
    </section>

    <footer>
      <div>Apache-2.0 · Zero core dependencies · Copyright 2026 Moutasem Akkad</div>
      <div>
        <a href="{REPO_URL}">Repository</a> ·
        <a href="{REPO_URL}/blob/main/docs/QUICKSTART.md">Quickstart</a> ·
        <a href="{REPO_URL}/blob/main/docs/CASE_STUDY.md">Case Study</a> ·
        <a href="llms.txt">llms.txt</a>
      </div>
    </footer>
  </div>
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
    (out_dir / "robots.txt").write_text(
        f"User-agent: *\nAllow: /\nSitemap: {SITE_URL}/sitemap.xml\n",
        encoding="utf-8",
    )
    (out_dir / "sitemap.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"  <url><loc>{SITE_URL}/</loc></url>\n"
        f"  <url><loc>{SITE_URL}/verdict.html</loc></url>\n"
        f"  <url><loc>{SITE_URL}/steward_review.html</loc></url>\n"
        f"  <url><loc>{SITE_URL}/llms.txt</loc></url>\n"
        "</urlset>\n",
        encoding="utf-8",
    )
    shutil.copyfile(ROOT / "llms.txt", out_dir / "llms.txt")
    print(f"built static site in {out_dir} ({len(results)} benchmark rows)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
