#!/usr/bin/env python3
"""
ReportGenerator.py — Combine multiple TXT review files into one HTML + (optional) landscape PDF.

For each issue/bullet under High/Medium/Low sections, the report shows:
  - Full details text
  - Extracted suggestion / fix text (if present)
  - The nearest code snippet (``` fenced) associated with that point
  - Any file:line references found

Usage:
  python3 ReportGenerator.py reports/*.txt --title "Combined Review" --outdir Reports --pdf

Optional deps:
  pip install weasyprint matplotlib pdfkit
  # For pdfkit backend you also need wkhtmltopdf installed system-wide.
"""

from __future__ import annotations
import argparse
import base64
import datetime as dt
import glob
import io
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

# Charts (optional)
try:
    import matplotlib.pyplot as plt
except Exception:
    plt = None

# ---------- PDF backends ----------
def try_weasyprint(html_path: Path, pdf_path: Path) -> bool:
    try:
        from weasyprint import HTML  # type: ignore
        # Landscape via @page rule
        css = "data:text/css,@page{size:A4 landscape;margin:12mm}"
        HTML(filename=str(html_path)).write_pdf(str(pdf_path), stylesheets=[css])
        return True
    except Exception as e:
        print(f"ℹ️  WeasyPrint unavailable or failed: {e}", file=sys.stderr)
        return False

def try_pdfkit(html_path: Path, pdf_path: Path) -> bool:
    try:
        import pdfkit  # type: ignore
        options = {"orientation": "Landscape", "page-size": "A4"}
        pdfkit.from_file(str(html_path), str(pdf_path), options=options)
        return True
    except Exception as e:
        print(f"ℹ️  pdfkit/wkhtmltopdf unavailable or failed: {e}", file=sys.stderr)
        return False

# ---------- Models ----------
@dataclass
class Issue:
    severity: str                  # "High" | "Medium" | "Low"
    title: str                     # bullet line (first sentence often best)
    details: str                   # everything collected under this bullet (non-code), minus suggestion text
    suggestion: str = ""           # text after "Fix:" / "Suggestion:" / "Mitigation:" etc.
    code_snippet: str = ""         # fenced ``` code closest to this bullet
    locations: List[str] = field(default_factory=list)  # e.g., ["file.py:123", "module/x.cpp:45"]

# ---------- Parsing ----------
SEVERITY_MAP = {"high": "High", "medium": "Medium", "low": "Low",
                "critical": "High", "major": "Medium", "minor": "Low"}

HEAD_RE = re.compile(r"^\s*(#+|\d+[\.\)])?\s*(high|medium|low)\s+priority", re.IGNORECASE)
BULLET_RE = re.compile(r"^\s*(-|\*|\d+[\.\)])\s+")
TAG_RE = re.compile(r"\[(high|medium|low)\]", re.IGNORECASE)
LOC_RE = re.compile(r"([A-Za-z0-9_\-./]+?\.\w+):(\d+)")  # file.ext:123 style

FIX_LABEL_RE = re.compile(r"^\s*(fix|suggestion|mitigation)\s*[:\-]\s*", re.IGNORECASE)

def parse_one_txt(path: Path) -> List[Issue]:
    txt = path.read_text(encoding="utf-8", errors="ignore")
    lines = txt.splitlines()

    issues: List[Issue] = []
    current_sev: Optional[str] = None
    in_code = False

    # State for the "current" bullet/issue under a severity
    cur_title: Optional[str] = None
    detail_buf: List[str] = []
    suggestion_buf: List[str] = []
    code_bufs_for_current: List[str] = []
    collecting_suggestion = False

    def flush_current():
        nonlocal cur_title, detail_buf, suggestion_buf, code_bufs_for_current, collecting_suggestion
        if cur_title is None:
            return
        # Build Issue
        details = "\n".join(line for line in detail_buf).strip()
        suggestion = "\n".join(line for line in suggestion_buf).strip()
        code_snip = "\n\n---\n".join(cb.strip() for cb in code_bufs_for_current if cb.strip())

        # Extract locations from details/title
        locs = set()
        for s in [cur_title, details, suggestion]:
            for m in LOC_RE.finditer(s or ""):
                locs.add(f"{m.group(1)}:{m.group(2)}")

        issues.append(Issue(
            severity=current_sev or "Low",
            title=cur_title.strip(),
            details=details,
            suggestion=suggestion,
            code_snippet=code_snip,
            locations=sorted(locs),
        ))
        # Reset
        cur_title = None
        detail_buf = []
        suggestion_buf = []
        code_bufs_for_current = []
        collecting_suggestion = False

    # We also capture code blocks so we can attach them to the nearest bullet
    current_code_buffer: List[str] = []

    for raw in lines:
        line = raw.rstrip("\n")

        # Toggle code block on fenced triple backticks
        if line.strip().startswith("```"):
            in_code = not in_code
            if in_code:
                # starting a code block
                current_code_buffer = []
            else:
                # closing a code block
                code_text = "\n".join(current_code_buffer)
                if cur_title is not None:
                    code_bufs_for_current.append(code_text)
                current_code_buffer = []
            continue

        if in_code:
            current_code_buffer.append(line)
            continue

        # New severity heading?
        mh = HEAD_RE.search(line)
        if mh:
            # finish any open bullet before switching severity
            flush_current()
            sev = mh.group(2).lower()
            current_sev = SEVERITY_MAP.get(sev, "Low")
            continue

        # New bullet under current severity?
        if current_sev and BULLET_RE.match(line):
            # Finish previous bullet
            flush_current()
            # Start new bullet
            bullet_text = BULLET_RE.sub("", line).strip()
            # If bullet has an inline [High] etc, strip tag but let severity remain current
            bullet_text = TAG_RE.sub("", bullet_text).strip()
            cur_title = bullet_text
            detail_buf = []
            suggestion_buf = []
            code_bufs_for_current = []
            collecting_suggestion = False
            continue

        # If we have a bullet open, collect content
        if cur_title is not None:
            # Start of suggestion block? (e.g., "Fix: ..." or "Suggestion: ...")
            if FIX_LABEL_RE.match(line):
                collecting_suggestion = True
                # Strip the "Fix:" label and store the rest
                suggestion_buf.append(FIX_LABEL_RE.sub("", line).strip())
            else:
                # blank line ends suggestion run (but we keep collecting details below)
                if collecting_suggestion and line.strip() == "":
                    collecting_suggestion = False
                # Accumulate into the right buffer
                (suggestion_buf if collecting_suggestion else detail_buf).append(line)

    # Flush tail
    flush_current()

    # Fallback: if we found no bullets under headings, try ["- [High] ..."] style
    if not issues:
        cur_tag_sev = None
        cur_title = None
        detail_buf = []
        suggestion_buf = []
        code_bufs_for_current = []
        collecting_suggestion = False
        in_code = False
        current_code_buffer = []

        def flush_tag_issue():
            nonlocal cur_title, detail_buf, suggestion_buf, code_bufs_for_current
            if cur_title is None:
                return
            details = "\n".join(detail_buf).strip()
            suggestion = "\n".join(suggestion_buf).strip()
            code_snip = "\n\n---\n".join(cb.strip() for cb in code_bufs_for_current if cb.strip())
            locs = set()
            for s in [cur_title, details, suggestion]:
                for m in LOC_RE.finditer(s or ""):
                    locs.add(f"{m.group(1)}:{m.group(2)}")
            issues.append(Issue(
                severity=cur_tag_sev or "Low",
                title=cur_title.strip(),
                details=details, suggestion=suggestion,
                code_snippet=code_snip, locations=sorted(locs)
            ))
            cur_title = None
            detail_buf = []
            suggestion_buf = []
            code_bufs_for_current = []

        for raw in lines:
            line = raw.rstrip("\n")
            if line.strip().startswith("```"):
                in_code = not in_code
                if in_code:
                    current_code_buffer = []
                else:
                    code_text = "\n".join(current_code_buffer)
                    if cur_title is not None:
                        code_bufs_for_current.append(code_text)
                    current_code_buffer = []
                continue
            if in_code:
                current_code_buffer.append(line)
                continue

            if BULLET_RE.match(line):
                # Example: "- [High] something ..."
                mt = TAG_RE.search(line)
                if mt:
                    # Finish previous
                    flush_tag_issue()
                    cur_tag_sev = SEVERITY_MAP.get(mt.group(1).lower(), "Low")
                    cur_title = TAG_RE.sub("", BULLET_RE.sub("", line)).strip()
                    collecting_suggestion = False
                    continue

            if cur_title is not None:
                if FIX_LABEL_RE.match(line):
                    collecting_suggestion = True
                    suggestion_buf.append(FIX_LABEL_RE.sub("", line).strip())
                else:
                    if collecting_suggestion and line.strip() == "":
                        collecting_suggestion = False
                    (suggestion_buf if collecting_suggestion else detail_buf).append(line)

        flush_tag_issue()

    return issues

# ---------- Chart ----------
def bar_chart_data_uri(counts: Dict[str, int]) -> str:
    if plt is None:
        return ""
    labels = ["High", "Medium", "Low"]
    values = [counts.get(k, 0) for k in labels]
    fig, ax = plt.subplots(figsize=(7.5, 3.2))
    ax.bar(labels, values)
    ax.set_title("Issues by Severity (Combined)")
    ax.set_ylabel("Count")
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150)
    plt.close(fig)
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

# ---------- HTML ----------
CSS = """
body { font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, Arial; color:#222; line-height:1.45; }
.container { max-width: 1200px; margin: 22px auto; padding: 0 16px; }
h1 { margin: 0 0 8px; font-size: 1.6rem; }
h2 { margin: 18px 0 8px; font-size: 1.25rem; }
small { color:#666; }
.kpi { display:flex; gap: 12px; margin: 10px 0 12px; }
.kpi div { border:1px solid #e5e7eb; border-radius:8px; padding:10px 12px; background:#fafafa; min-width: 120px; text-align:center;}
.kpi .label { font-weight:700; }
.kpi .val { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 1.2rem; }
table { border-collapse: collapse; width: 100%; font-size: 0.94rem; table-layout: fixed; }
th, td { border: 1px solid #e5e7eb; padding: 8px 10px; vertical-align: top; word-wrap: break-word; }
th { background: #f8fafc; text-align: left; }
.sev-high { color:#b91c1c; font-weight:700; }
.sev-medium { color:#b45309; font-weight:700; }
.sev-low { color:#2563eb; font-weight:700; }
pre, code { background:#f6f8fa; border:1px solid #e5e7eb; border-radius:6px; padding: 6px 8px; }
.badge { display:inline-block; border:1px solid #e5e7eb; border-radius:14px; padding:2px 8px; background:#fff; margin-right:6px; }
.footer { color:#777; font-size: 0.85rem; margin-top: 20px; }
"""

def escape_html(s: str) -> str:
    return s.replace("&","&amp;").replace("<","&lt;").replace(">","&gt;")

def build_html(title: str, issues: List[Issue]) -> str:
    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    counts = {"High": 0, "Medium": 0, "Low": 0}
    for i in issues:
        counts[i.severity] = counts.get(i.severity, 0) + 1

    # small chart at top (optional)
    chart_uri = bar_chart_data_uri(counts) if sum(counts.values()) > 0 else ""

    # sort issues High -> Medium -> Low, then by title
    sev_order = {"High": 0, "Medium": 1, "Low": 2}
    issues_sorted = sorted(issues, key=lambda x: (sev_order.get(x.severity, 3), x.title.lower()))

    # helper to escape and to render optional blocks
    def esc(s: str) -> str:
        return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    def block(label: str, body: str) -> str:
        if not body or not body.strip():
            return ""
        return (f"<div class='subblock'><div class='subblock-label'>{label}</div>"
                f"<div class='subblock-body'>{body}</div></div>")

    # CSS tuned for the new layout
    CSS2 = CSS + """
.rowbox { padding: 8px 10px; background:#fff; border:1px solid #e5e7eb; border-radius:8px; }
.subblock { margin-top:10px; }
.subblock-label { font-weight:700; color:#374151; margin-bottom:4px; }
.subblock-body { white-space:pre-wrap; word-break:break-word; }
.codebox { background:#f6f8fa; border:1px solid #e5e7eb; border-radius:6px; padding:8px 10px; overflow:auto; }
.table-compact { border-collapse: collapse; width: 100%; font-size: 0.94rem; table-layout: fixed; }
.table-compact th, .table-compact td { border: 1px solid #e5e7eb; padding: 8px 10px; vertical-align: top; }
.table-compact th { background:#f8fafc; }
/* Column width settings */
    th:nth-child(1), td:nth-child(1) { width: 5%; }   /* Serial Number */
    th:nth-child(2), td:nth-child(2) { width: 10%; }  /* Severity */
    th:nth-child(3), td:nth-child(3) { width: 85%; }  /* Title + Details */
"""

    # build rows (only #:, Severity, Title columns)
    rows_html: List[str] = []
    for idx, it in enumerate(issues_sorted, 1):
        sev_cls = "sev-high" if it.severity == "High" else ("sev-medium" if it.severity == "Medium" else "sev-low")
        title_html = f"<strong>{esc(it.title)}</strong>"
        # detail blocks inside the same row
        details_html = esc(it.details.strip()) if it.details else ""
        sugg_html = esc(it.suggestion.strip()) if it.suggestion else ""
        code_html = f"<div class='codebox'><code>{esc(it.code_snippet.strip())}</code></div>" if it.code_snippet.strip() else ""
        loc_html = "<br>".join(esc(x) for x in it.locations) if it.locations else ""

        inner = []
        inner.append(block("Details", details_html))
        inner.append(block("Suggestion", sugg_html))
        if code_html:
            inner.append(block("Code Snippet", code_html))
        inner.append(block("Locations", loc_html))
        inner_html = "".join(x for x in inner if x)

        rows_html.append(
            "<tr>"
            f"<td style='width:48px'>{idx}</td>"
            f"<td class='{sev_cls}' style='width:100px'>{it.severity}</td>"
            f"<td>"
            f"<div class='rowbox'>{title_html}{inner_html}</div>"
            "</td>"
            "</tr>"
        )

    html = []
    html.append("<!doctype html><html><head><meta charset='utf-8'>")
    html.append(f"<title>{title}</title><style>{CSS2}</style></head><body><div class='container'>")
    html.append(f"<h1>{title}</h1><small>Generated: {ts}</small>")

    # KPIs
    html.append("<div class='kpi'>")
    html.append(f"<div><div class='label sev-high'>High</div><div class='val'>{counts['High']}</div></div>")
    html.append(f"<div><div class='label sev-medium'>Medium</div><div class='val'>{counts['Medium']}</div></div>")
    html.append(f"<div><div class='label sev-low'>Low</div><div class='val'>{counts['Low']}</div></div>")
    html.append("</div>")

    if chart_uri:
        html.append("<h2>Overview</h2>")
        html.append(f"<img alt='Severity Chart' src='{chart_uri}' style='max-width: 820px; display:block; margin: 8px 0 14px;'>")

    # new compact table layout
    html.append("<h2>Combined Issues</h2>")
    html.append("<table class='table-compact'><thead><tr>"
                "<th>#</th><th>Severity</th><th>Title & Details</th>"
                "</tr></thead><tbody>")
    if rows_html:
        html.extend(rows_html)
    else:
        html.append("<tr><td colspan='3'><em>No issues detected.</em></td></tr>")
    html.append("</tbody></table>")

    html.append("<div class='footer'>Generated by ReportGenerator.py</div>")
    html.append("</div></body></html>")
    return "".join(html)


# ---------- Inputs expansion ----------
def expand_inputs(inputs: List[str]) -> List[Path]:
    files: List[Path] = []
    for arg in inputs:
        p = Path(arg)
        if p.is_dir():
            files.extend(sorted(p.glob("*.txt")))
        else:
            matches = [Path(m) for m in glob.glob(arg)]
            if not matches and p.exists() and p.suffix.lower() == ".txt":
                matches = [p]
            files.extend(sorted(matches))
    # unique
    seen = {}
    for f in files:
        if f.suffix.lower() == ".txt":
            seen[str(f.resolve())] = f
    return list(seen.values())

# ---------- Main ----------
def main():
    ap = argparse.ArgumentParser(description="Build combined HTML + (optional) landscape PDF from TXT review files.")
    ap.add_argument("inputs", nargs="+", help="TXT paths, globs, or directories (e.g., reports/*.txt)")
    ap.add_argument("--title", default="Combined Code Review Report")
    ap.add_argument("--outdir", default="Reports")
    ap.add_argument("--pdf", action="store_true", help="Also write a landscape PDF")
    args = ap.parse_args()

    outdir = Path(args.outdir).resolve()
    outdir.mkdir(parents=True, exist_ok=True)

    txt_files = expand_inputs(args.inputs)
    if not txt_files:
        print("❌ No .txt files resolved from inputs.", file=sys.stderr)
        sys.exit(1)

    print("Found TXT files:")
    for p in txt_files:
        print(" •", p)

    # Parse all files into a single combined list of issues
    combined_issues: List[Issue] = []
    for p in txt_files:
        combined_issues.extend(parse_one_txt(p))

    # Build HTML
    stamp = dt.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    html_path = outdir / f"Combined_Report_{stamp}.html"
    html = build_html(args.title, combined_issues)
    html_path.write_text(html, encoding="utf-8")
    print(f"✅ HTML written: {html_path}")

    # PDF (landscape)
    if args.pdf:
        pdf_path = outdir / f"Combined_Report_{stamp}.pdf"
        ok = try_weasyprint(html_path, pdf_path) or try_pdfkit(html_path, pdf_path)
        if ok:
            print(f"✅ PDF written (landscape): {pdf_path}")
        else:
            print("⚠️  Could not export PDF. Install `weasyprint` (preferred) or `pdfkit` + `wkhtmltopdf`.", file=sys.stderr)

if __name__ == "__main__":
    main()
