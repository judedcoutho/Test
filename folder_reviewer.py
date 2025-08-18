#!/usr/bin/env python3
"""
folder_reviewer.py — Lightweight Python repo reviewer (folder-aware)

- Scans a folder (default: ./CodeToReview) for *.py files
- Runs ruff (lint), bandit (security), and pip-audit (deps) if requirements.txt exists
- Filters static findings per-file
- Chunks each file line-wise with overlap
- Calls a small local LLM via Ollama (e.g., qwen2.5-coder:1.5b) per chunk
- Synthesizes per-file Markdown reports and a master summary

Usage examples:
  python folder_reviewer.py --root CodeToReview --model qwen2.5-coder:1.5b
  python folder_reviewer.py --root CodeToReview --lines 120 --overlap 20 --ctx 4096 --outdir reports

Prereqs:
  - Python 3.9+
  - Ollama running locally (default URL http://localhost:11434)
  - pip install ruff bandit pip-audit requests (bandit/pip-audit optional)
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Any, Tuple, Optional

try:
    import requests  # type: ignore
except Exception:
    requests = None  # we can fallback to curl

DEFAULT_ROOT = "CodeToReview"
DEFAULT_OUTDIR = "reports"
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://10.1.1.110:11434/ollama/api/generate")

SYSTEM_PROMPT = """You are a strict senior Python code reviewer.
Prioritize SECURITY, correctness, and maintainability. Be concise but specific.
When safe, propose minimal patch diffs (unified format) and small pytest snippets.
Output GitHub-flavored Markdown. Do not fabricate code outside the provided chunk.
"""

CHUNK_USER_PROMPT_TEMPLATE = """Project context (optional):
{context}

Static analysis highlights for THIS file (JSON, may be empty):
{static_json}

Now review this Python code CHUNK (part {part}/{total}) from file `{relpath}`:
```python
{code_chunk}
```

Tasks:
1) List concrete issues (security first), with file:line spans if visible.
2) Suggest minimal patches as unified diff hunks when confident.
3) Note exceptions/edge cases and performance pitfalls.
4) Propose 1–2 unit tests (pytest) for new/changed logic.
5) Keep under 120 lines. If the chunk is fine, say so briefly.
"""

SYNTH_PROMPT_TEMPLATE = """You are consolidating multiple chunk reviews for ONE file.
Produce a single actionable Markdown report with:
- Executive summary (bullets)
- Critical issues (security/correctness) with locations
- Other issues (style/maintainability/perf)
- Suggested patch hunks (grouped)
- Suggested tests (pytest)
- Short checklist to pass CI
De-duplicate overlapping findings. Keep under 300 lines.

Partial Reviews (JSON list of markdown strings):
{partial_json}
"""

MASTER_PROMPT_TEMPLATE = """You are consolidating per-file review summaries for a small Python project.
Write a top-level Markdown summary with:
- Overall risks and hotspots
- File-by-file bullet highlights (1–4 bullets each)
- Short recommendation plan (ordered)
Keep it under 200 lines.

Per-file executive summaries (JSON list of strings):
{file_summaries_json}
"""

# ------------------------- helpers -------------------------

def run_cmd(cmd: List[str], cwd: Optional[Path] = None) -> str:
    """Run a command and return stdout (or error output)."""
    try:
        out = subprocess.check_output(
            cmd, stderr=subprocess.STDOUT,
            cwd=str(cwd) if cwd else None, text=True
        )
        return out
    except subprocess.CalledProcessError as e:
        return e.output

def run_tool_json(cmd: List[str], cwd: Optional[Path] = None) -> Dict[str, Any]:
    """Run a command and parse stdout as JSON; return {'_raw': ...} on failure."""
    out = run_cmd(cmd, cwd)
    try:
        return json.loads(out) if out.strip() else {}
    except Exception:
        return {"_raw": out}

def discover_py_files(root: Path) -> List[Path]:
    """Find all .py files under root (recursively)."""
    return sorted([p for p in root.rglob("*.py") if p.is_file()])

def chunk_lines(text: str, lines: int, overlap: int) -> List[str]:
    """Split text into line-based chunks with overlap."""
    arr = text.splitlines()
    n = len(arr)
    res: List[str] = []
    i = 0
    # Ensure sane values
    lines = max(1, lines)
    overlap = max(0, min(overlap, lines - 1))
    while i < n:
        j = min(i + lines, n)
        res.append("\n".join(arr[i:j]))
        if j == n:
            break
        i = max(j - overlap, i + 1)
    return res

def call_ollama(model: str, prompt: str, num_ctx: int = 4096, temperature: float = 0.2) -> str:
    """Call Ollama /api/generate with a system prompt and return the response text."""
    payload = {
        "model": model,
        "prompt": prompt,
        "options": {"num_ctx": num_ctx, "temperature": temperature},
        "system": SYSTEM_PROMPT,
        "stream": False,
    }
    if requests is not None:
        r = requests.post(OLLAMA_URL, json=payload, timeout=180)
        r.raise_for_status()
        data = r.json()
        return data.get("response", "").strip()
    # fallback to curl
    import subprocess as _sub, json as _json
    p = _sub.run(
        ["curl", "-s", "-X", "POST", OLLAMA_URL, "-H", "Content-Type: application/json", "-d", _json.dumps(payload)],
        capture_output=True, text=True
    )
    if p.returncode != 0:
        return f"ERROR calling Ollama: {p.stderr}"
    try:
        return _json.loads(p.stdout).get("response", "").strip()
    except Exception:
        return p.stdout.strip()

# ------------------------- static tools -------------------------

def run_ruff(root: Path) -> List[Dict[str, Any]]:
    """Run ruff on the whole folder and return a list of findings."""
    if shutil.which("ruff"):
        data = run_tool_json(["ruff", "check", str(root), "--output-format", "json"])
        if isinstance(data, list):
            return data
        # some versions wrap in {"results": [...]}
        return data.get("results", data) if isinstance(data, dict) else []
    return []

def run_bandit(root: Path) -> Dict[str, Any]:
    """Run bandit recursively; return JSON dict."""
    if shutil.which("bandit"):
        tmp = root / ".bandit.json"
        run_cmd(["bandit", "-r", str(root), "-f", "json", "-o", str(tmp)])
        try:
            return json.loads(tmp.read_text())
        except Exception:
            return {"_raw": tmp.read_text() if tmp.exists() else ""}
        finally:
            try:
                tmp.unlink()
            except Exception:
                pass
    return {}

def run_pip_audit(root: Path) -> Dict[str, Any]:
    """Run pip-audit if requirements.txt exists; return JSON dict."""
    req = root / "requirements.txt"
    if req.exists() and shutil.which("pip-audit"):
        tmp = root / ".pip_audit.json"
        run_cmd(["pip-audit", "-r", str(req), "-f", "json", "-o", str(tmp)], cwd=root)
        try:
            return json.loads(tmp.read_text())
        except Exception:
            return {"_raw": tmp.read_text() if tmp.exists() else ""}
        finally:
            try:
                tmp.unlink()
            except Exception:
                pass
    return {}

def filter_static_for_file(relpath: str, ruff_all: List[Dict[str, Any]], bandit_all: Dict[str, Any]) -> Dict[str, Any]:
    """Filter ruff/bandit results to only those that correspond to relpath."""
    # Ruff 'filename' is usually a relative path from invocation dir
    ruff_file = [r for r in ruff_all if r.get("filename") == relpath]

    # Bandit often reports absolute paths; match by suffix
    bandit_res = []
    try:
        for r in bandit_all.get("results", []):
            fn = r.get("filename") or ""
            if fn.endswith(relpath):
                bandit_res.append(r)
    except Exception:
        pass

    return {"ruff": ruff_file, "bandit": bandit_res}

# ------------------------- main worker -------------------------

def review_file(
    file_path: Path,
    root: Path,
    model: str,
    ctx: int,
    lines: int,
    overlap: int,
    static_for_file: Dict[str, Any],
    project_context: str
) -> Tuple[str, str]:
    """LLM-review a single file (chunked), return (final_report_md, exec_summary_text)."""
    text = file_path.read_text(encoding="utf-8", errors="ignore")
    chunks = chunk_lines(text, lines, overlap)
    rel = str(file_path.relative_to(root))

    partial_md: List[str] = []
    for i, ch in enumerate(chunks, start=1):
        sj = static_for_file if i == 1 else {}
        prompt = CHUNK_USER_PROMPT_TEMPLATE.format(
            context=project_context or "(none)",
            static_json=json.dumps(sj),
            code_chunk=ch,
            part=i, total=len(chunks),
            relpath=rel
        )
        print(f"[LLM] {rel} chunk {i}/{len(chunks)} ...", file=sys.stderr)
        resp = call_ollama(model, prompt, num_ctx=ctx)
        partial_md.append(resp)

    synth_prompt = SYNTH_PROMPT_TEMPLATE.format(partial_json=json.dumps(partial_md))
    final_report = call_ollama(model, synth_prompt, num_ctx=ctx)

    # Build an executive summary sample from the partials (first lines)
    exec_summary_lines: List[str] = []
    for md in partial_md:
        lines_md = [ln for ln in md.splitlines() if ln.strip()]
        exec_summary_lines.extend(lines_md[:10])
        if len(exec_summary_lines) > 20:
            break
    summary_text = "\n".join(exec_summary_lines[:20]) if exec_summary_lines else "(No summary extracted.)"

    return final_report, summary_text

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=str, default=DEFAULT_ROOT, help="Folder containing Python files (default: CodeToReview)")
    ap.add_argument("--model", type=str, default="qwen2.5-coder:1.5b", help="Ollama model name")
    ap.add_argument("--ctx", type=int, default=4096, help="Context tokens")
    ap.add_argument("--lines", type=int, default=120, help="Lines per chunk")
    ap.add_argument("--overlap", type=int, default=20, help="Overlap between chunks (lines)")
    ap.add_argument("--context", type=str, default="", help="Optional project context string")
    ap.add_argument("--outdir", type=str, default=DEFAULT_OUTDIR, help="Output directory for reports")
    args = ap.parse_args()

    root = Path(args.root).resolve()
    if not root.exists():
        print(f"Root folder not found: {root}", file=sys.stderr)
        sys.exit(1)
    outdir = Path(args.outdir).resolve()
    outdir.mkdir(parents=True, exist_ok=True)

    py_files = discover_py_files(root)
    if not py_files:
        print("No Python files found.", file=sys.stderr)
        sys.exit(0)

    # Static scans (folder-wide)
    print("[SCAN] Running ruff ...", file=sys.stderr)
    ruff_all = run_ruff(root)
    print("[SCAN] Running bandit ...", file=sys.stderr)
    bandit_all = run_bandit(root)
    print("[SCAN] Running pip-audit (if requirements.txt) ...", file=sys.stderr)
    pip_audit = run_pip_audit(root)

    master_summaries: List[str] = []
    for fp in py_files:
        rel = str(fp.relative_to(root))
        static_for_file = filter_static_for_file(rel, ruff_all, bandit_all)
        report_md, exec_summary = review_file(
            fp, root, args.model, args.ctx, args.lines, args.overlap, static_for_file, args.context
        )

        # Write per-file report
        out_path = outdir / f"{rel.replace('/', '_')}.md"
        header = f"# Review Report: {rel}\n\nModel: `{args.model}`  \nGenerated: local run\n\n---\n"
        static_section = "## Static Analysis (this file)\n\n```json\n" + json.dumps(static_for_file, indent=2) + "\n```\n\n"
        deps_section = ""
        if pip_audit:
            deps_section = "## Dependency Audit (project)\n\n```json\n" + json.dumps(pip_audit, indent=2) + "\n```\n\n"
        body = report_md if report_md else "_No synthesis returned._"
        out_path.write_text(header + static_section + deps_section + body, encoding="utf-8")
        print(f"[WRITE] {out_path}", file=sys.stderr)
        master_summaries.append(f"### {rel}\n\n{exec_summary}\n")

    # Master summary report
    consolidated_prompt = MASTER_PROMPT_TEMPLATE.format(file_summaries_json=json.dumps(master_summaries))
    master_md_body = call_ollama(args.model, consolidated_prompt, num_ctx=args.ctx)
    master_path = outdir / "MASTER_REPORT.md"
    deps_block = ""
    if pip_audit:
        deps_block = "\n\n## Project Dependency Audit\n\n```json\n" + json.dumps(pip_audit, indent=2) + "\n```\n"
    master_md = f"# Master Review Summary: {root.name}\n\nModel: `{args.model}`\n\n" + (master_md_body or "_No synthesis returned._") + deps_block
    master_path.write_text(master_md, encoding="utf-8")
    print(f"[WRITE] {master_path}", file=sys.stderr)

if __name__ == "__main__":
    main()
