#!/usr/bin/env python3
"""
review_folder_all.py — Review every supported code file in a folder, show progress, and write TXT reports.

Usage:
  python review_folder_all.py
  python review_folder_all.py --root CodeToReview --outdir reports

What it does:
- Scans <root> (default ./CodeToReview) for files in supported languages
- Prints a queue of files to be reviewed
- For each file:
    * Detects language by extension
    * Shows step-by-step progress (Step i/N: <tool>)
    * Runs only the tools that make sense for that language (skips missing tools)
    * Writes a TXT report per file: Summary + Raw tool output paths (and the outputs themselves)

Notes:
- Install whichever tools you need for your languages (see per-language comments below).
- Some tools need project context (e.g., pip-audit needs requirements.txt; SpotBugs needs a built JAR).
"""

from __future__ import annotations
import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from datetime import datetime
import textwrap
# ---------------- Utilities ----------------

def which(cmd: str) -> bool:
    return shutil.which(cmd) is not None

def sh(cmd: List[str], cwd: Optional[Path] = None) -> Tuple[int, str]:
    try:
        out = subprocess.check_output(cmd, stderr=subprocess.STDOUT, cwd=str(cwd) if cwd else None, text=True)
        return 0, out
    except subprocess.CalledProcessError as e:
        return e.returncode, e.output

def write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")

def shlex_escape(s: str) -> str:
    # Minimal escape for bash -lc usage
    return "'" + s.replace("'", "'\"'\"'") + "'"

def count_json_findings(tool: str, raw_text: str) -> Optional[int]:
    """
    Try to extract a basic "count" from JSON outputs for summary.
    Returns None if not JSON or cannot infer.
    """
    try:
        data = json.loads(raw_text)
    except Exception:
        return None

    if tool == "ruff":
        # ruff JSON can be a list of findings or {"results": [...]}
        if isinstance(data, list):
            return len(data)
        if isinstance(data, dict) and "results" in data and isinstance(data["results"], list):
            return len(data["results"])
    if tool == "bandit":
        # bandit: {"results": [...]}
        if isinstance(data, dict) and isinstance(data.get("results"), list):
            return len(data["results"])
    if tool in ("pip-audit", "safety"):
        # pip-audit returns list of vulnerabilities or object with "dependencies"
        if isinstance(data, list):
            return len(data)
        if isinstance(data, dict):
            # try common shapes
            if "vulnerabilities" in data and isinstance(data["vulnerabilities"], list):
                return len(data["vulnerabilities"])
            if "dependencies" in data and isinstance(data["dependencies"], list):
                # sum advisories
                c = 0
                for dep in data["dependencies"]:
                    advisories = dep.get("vulns") or dep.get("advisories") or []
                    if isinstance(advisories, list):
                        c += len(advisories)
                return c
    if tool == "mypy":
        # not JSON by default in this script; skip
        return None
    if tool == "radon":
        # radon cc -j returns dict mapping files -> list of fn blocks
        if isinstance(data, dict):
            # Count "C or worse" complexity blocks if available
            c = 0
            for _, blocks in data.items():
                if isinstance(blocks, list):
                    for b in blocks:
                        grade = b.get("rank")
                        if grade and grade.upper() >= "C":
                            c += 1
            return c
    if tool in ("cppcheck", "spotbugs", "findsecbugs", "pmd", "eslint", "htmlhint", "stylelint", "sqlfluff"):
        # Many of these are XML/JSON; rough heuristic:
        if isinstance(data, list):
            return len(data)
        if isinstance(data, dict):
            # try common containers
            for key in ("results", "messages", "files", "violations", "issues", "reports"):
                if key in data and isinstance(data[key], list):
                    return len(data[key])
    return None

# ---------------- Language detection ----------------

EXT_MAP = {
    "python": {".py"},
    "cpp":    {".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx"},
    "c":      {".c", ".h"},
    "php":    {".php"},
    "java":   {".java"},
    "js":     {".js", ".jsx", ".ts", ".tsx"},
    "web":    {".html", ".htm", ".css", ".scss"},
    "sql":    {".sql", ".ddl", ".dml"},
}

def detect_language(file: Path) -> Optional[str]:
    ext = file.suffix.lower()
    for lang, exts in EXT_MAP.items():
        if ext in exts:
            return lang
    return None

def discover_supported_files(root: Path) -> List[Path]:
    files: List[Path] = []
    for lang, exts in EXT_MAP.items():
        for ext in exts:
            files.extend(root.rglob(f"*{ext}"))
    files = [p for p in files if p.is_file()]
    files.sort()
    return files

# ---------------- Per-language runners ----------------

def run_python(file: Path, root: Path, raw_dir: Path) -> List[Tuple[str, str, Path, str]]:
    """
    Returns list of tuples: (tool_name, status, raw_path, raw_text)
    Install:
      pip install ruff bandit pip-audit mypy radon
    """
    entries: List[Tuple[str, str, Path, str]] = []

    # ruff
    if which("ruff"):
        code, out = sh(["ruff", "check", str(file), "--output-format", "json"])
        out_path = raw_dir / "python_ruff.json"
        write_text(out_path, out)
        entries.append(("ruff", "ok" if code in (0, 1) else f"rc={code}", out_path, out))
    else:
        entries.append(("ruff", "skipped (not installed)", raw_dir / "python_ruff.json", ""))

    # bandit
    if which("bandit"):
        tmp = raw_dir / "python_bandit.json"
        code, _ = sh(["bandit", "-r", str(file), "-f", "json", "-o", str(tmp)])
        out = tmp.read_text() if tmp.exists() else ""
        entries.append(("bandit", "ok" if tmp.exists() else f"rc={code}", tmp, out))
    else:
        entries.append(("bandit", "skipped (not installed)", raw_dir / "python_bandit.json", ""))

    # pip-audit (project-level)
    req = root / "requirements.txt"
    if req.exists() and which("pip-audit"):
        tmp = raw_dir / "python_pip_audit.json"
        code, _ = sh(["pip-audit", "-r", str(req), "-f", "json", "-o", str(tmp)], cwd=root)
        out = tmp.read_text() if tmp.exists() else ""
        entries.append(("pip-audit", "ok" if tmp.exists() else f"rc={code}", tmp, out))
    else:
        entries.append(("pip-audit", "skipped (requirements.txt missing or not installed)", raw_dir / "python_pip_audit.json", ""))

    # mypy (optional)
    if which("mypy"):
        code, out = sh(["mypy", str(file)])
        out_path = raw_dir / "python_mypy.txt"
        write_text(out_path, out)
        entries.append(("mypy", "ok" if code == 0 else f"rc={code}", out_path, out))
    else:
        entries.append(("mypy", "skipped (not installed)", raw_dir / "python_mypy.txt", ""))

    # radon (optional)
    if which("radon"):
        code, out = sh(["radon", "cc", str(file), "-j"])
        out_path = raw_dir / "python_radon.json"
        write_text(out_path, out)
        entries.append(("radon", "ok" if code == 0 else f"rc={code}", out_path, out))
    else:
        entries.append(("radon", "skipped (not installed)", raw_dir / "python_radon.json", ""))

    return entries

def run_cpp(file: Path, raw_dir: Path) -> List[Tuple[str, str, Path, str]]:
    """
    Install:
      sudo apt-get install clang-tidy cppcheck
    """
    entries: List[Tuple[str, str, Path, str]] = []

    if which("clang-tidy"):
        out_path = raw_dir / "cpp_clang_tidy.txt"
        code, out = sh(["clang-tidy", str(file)])
        write_text(out_path, out)
        entries.append(("clang-tidy", "ok" if code == 0 else f"rc={code}", out_path, out))
    else:
        entries.append(("clang-tidy", "skipped (not installed)", raw_dir / "cpp_clang_tidy.txt", ""))

    if which("cppcheck"):
        out_path = raw_dir / "cpp_cppcheck.xml"
        code, _ = sh(["bash", "-lc", f"cppcheck --enable=all --inline-suppr --xml {shlex_escape(str(file))} 2> {shlex_escape(str(out_path))}"])
        out = out_path.read_text() if out_path.exists() else ""
        entries.append(("cppcheck", "ok" if out_path.exists() else f"rc={code}", out_path, out))
    else:
        entries.append(("cppcheck", "skipped (not installed)", raw_dir / "cpp_cppcheck.xml", ""))

    return entries

def run_c(file: Path, raw_dir: Path) -> List[Tuple[str, str, Path, str]]:
    entries: List[Tuple[str, str, Path, str]] = []

    if which("clang-tidy"):
        out_path = raw_dir / "c_clang_tidy.txt"
        code, out = sh(["clang-tidy", str(file)])
        write_text(out_path, out)
        entries.append(("clang-tidy", "ok" if code == 0 else f"rc={code}", out_path, out))
    else:
        entries.append(("clang-tidy", "skipped (not installed)", raw_dir / "c_clang_tidy.txt", ""))

    if which("cppcheck"):
        out_path = raw_dir / "c_cppcheck.xml"
        code, _ = sh(["bash", "-lc", f"cppcheck --enable=all --std=c11 --inline-suppr --xml {shlex_escape(str(file))} 2> {shlex_escape(str(out_path))}"])
        out = out_path.read_text() if out_path.exists() else ""
        entries.append(("cppcheck", "ok" if out_path.exists() else f"rc={code}", out_path, out))
    else:
        entries.append(("cppcheck", "skipped (not installed)", raw_dir / "c_cppcheck.xml", ""))

    return entries

def run_php(file: Path, raw_dir: Path) -> List[Tuple[str, str, Path, str]]:
    """
    Install:
      composer global require phpstan/phpstan vimeo/psalm squizlabs/php_codesniffer phpmd/phpmd
    """
    entries: List[Tuple[str, str, Path, str]] = []

    if which("phpstan"):
        out_path = raw_dir / "php_phpstan.json"
        code, out = sh(["phpstan", "analyse", str(file), "--error-format=json"])
        write_text(out_path, out)
        entries.append(("phpstan", "ok" if code == 0 else f"rc={code}", out_path, out))
    else:
        entries.append(("phpstan", "skipped (not installed)", raw_dir / "php_phpstan.json", ""))

    if which("psalm"):
        out_path = raw_dir / "php_psalm.json"
        code, out = sh(["psalm", "--output-format=json", str(file)])
        write_text(out_path, out)
        entries.append(("psalm", "ok" if code == 0 else f"rc={code}", out_path, out))
    else:
        entries.append(("psalm", "skipped (not installed)", raw_dir / "php_psalm.json", ""))

    if which("phpcs"):
        out_path = raw_dir / "php_phpcs.json"
        code, out = sh(["phpcs", "--standard=PSR12", "--report=json", str(file)])
        write_text(out_path, out)
        entries.append(("phpcs", "ok" if code == 0 else f"rc={code}", out_path, out))
    else:
        entries.append(("phpcs", "skipped (not installed)", raw_dir / "php_phpcs.json", ""))

    if which("phpmd"):
        out_path = raw_dir / "php_phpmd.json"
        code, out = sh(["phpmd", str(file), "json", "cleancode,codesize,design,naming,unusedcode"])
        write_text(out_path, out)
        entries.append(("phpmd", "ok" if code == 0 else f"rc={code}", out_path, out))
    else:
        entries.append(("phpmd", "skipped (not installed)", raw_dir / "php_phpmd.json", ""))

    return entries

def run_java(file: Path, root: Path, raw_dir: Path) -> List[Tuple[str, str, Path, str]]:
    """
    Install:
      SpotBugs, PMD, FindSecBugs; make sure you have a built JAR in target/
    """
    entries: List[Tuple[str, str, Path, str]] = []

    if which("pmd"):
        out_path = raw_dir / "java_pmd.xml"
        code, out = sh(["pmd", "check", "-d", str(file), "-R", "category/java/bestpractices.xml", "-f", "xml"])
        write_text(out_path, out)
        entries.append(("pmd", "ok" if code == 0 else f"rc={code}", out_path, out))
    else:
        entries.append(("pmd", "skipped (not installed)", raw_dir / "java_pmd.xml", ""))

    jar_candidates = list((file.parent / "target").glob("*.jar")) + list((root / "target").glob("*.jar"))
    if which("spotbugs") and jar_candidates:
        out_path = raw_dir / "java_spotbugs.xml"
        code, out = sh(["spotbugs", "-textui", "-xml", "-output", str(out_path), str(jar_candidates[0])])
        # SpotBugs may write logs to stdout; append if any
        if out:
            write_text(out_path, (out_path.read_text() if out_path.exists() else "") + "\n" + out)
        entries.append(("spotbugs", "ok" if out_path.exists() else f"rc={code}", out_path, out_path.read_text() if out_path.exists() else ""))
    else:
        entries.append(("spotbugs", "skipped (not installed or no JAR)", raw_dir / "java_spotbugs.xml", ""))

    if which("findsecbugs.sh") and jar_candidates:
        out_path = raw_dir / "java_findsecbugs.xml"
        code, out = sh(["findsecbugs.sh", "-high", "-xml", "-output", str(out_path), str(jar_candidates[0])])
        if out:
            write_text(out_path, (out_path.read_text() if out_path.exists() else "") + "\n" + out)
        entries.append(("findsecbugs", "ok" if out_path.exists() else f"rc={code}", out_path, out_path.read_text() if out_path.exists() else ""))
    else:
        entries.append(("findsecbugs", "skipped (not installed or no JAR)", raw_dir / "java_findsecbugs.xml", ""))

    return entries

def run_js(file: Path, raw_dir: Path) -> List[Tuple[str, str, Path, str]]:
    """
    Install:
      npm i -D eslint typescript
    """
    entries: List[Tuple[str, str, Path, str]] = []

    if which("eslint"):
        out_path = raw_dir / "js_eslint.json"
        code, out = sh(["eslint", str(file), "-f", "json"])
        write_text(out_path, out)
        entries.append(("eslint", "ok" if code in (0, 1) else f"rc={code}", out_path, out))
    else:
        entries.append(("eslint", "skipped (not installed)", raw_dir / "js_eslint.json", ""))

    if which("tsc"):
        out_path = raw_dir / "js_tsc.txt"
        code, out = sh(["tsc", "--noEmit"])
        write_text(out_path, out)
        entries.append(("tsc", "ok" if code == 0 else f"rc={code}", out_path, out))
    else:
        entries.append(("tsc", "skipped (not installed)", raw_dir / "js_tsc.txt", ""))

    return entries

def run_web(file: Path, raw_dir: Path) -> List[Tuple[str, str, Path, str]]:
    """
    Install:
      npm i -D htmlhint stylelint
    """
    entries: List[Tuple[str, str, Path, str]] = []

    if which("htmlhint") and file.suffix.lower() in {".html", ".htm"}:
        out_path = raw_dir / "web_htmlhint.json"
        code, out = sh(["htmlhint", str(file), "--format", "json"])
        write_text(out_path, out)
        entries.append(("htmlhint", "ok" if code in (0, 1) else f"rc={code}", out_path, out))
    else:
        if file.suffix.lower() in {".html", ".htm"}:
            entries.append(("htmlhint", "skipped (not installed)", raw_dir / "web_htmlhint.json", ""))

    if which("stylelint") and file.suffix.lower() in {".css", ".scss"}:
        out_path = raw_dir / "web_stylelint.json"
        code, out = sh(["stylelint", str(file), "-f", "json"])
        write_text(out_path, out)
        entries.append(("stylelint", "ok" if code in (0, 2) else f"rc={code}", out_path, out))
    else:
        if file.suffix.lower() in {".css", ".scss"}:
            entries.append(("stylelint", "skipped (not installed)", raw_dir / "web_stylelint.json", ""))

    return entries

def run_sql(file: Path, raw_dir: Path) -> List[Tuple[str, str, Path, str]]:
    """
    Install:
      pip install sqlfluff
    """
    entries: List[Tuple[str, str, Path, str]] = []

    if which("sqlfluff"):
        out_path = raw_dir / "sql_sqlfluff.json"
        code, out = sh(["sqlfluff", "lint", str(file), "--dialect", "mysql", "--format", "json"])
        write_text(out_path, out)
        entries.append(("sqlfluff", "ok" if code in (0, 1) else f"rc={code}", out_path, out))
    else:
        entries.append(("sqlfluff", "skipped (not installed)", raw_dir / "sql_sqlfluff.json", ""))

    return entries

# ---------------- Reporting ----------------

def build_summary(file: Path, lang: str, entries: List[Tuple[str, str, Path, str]]) -> str:
    lines = [f"File: {file}", f"Language: {lang}", ""]
    for tool, status, raw_path, raw_text in entries:
        count = count_json_findings(tool, raw_text)
        count_part = f" | findings: {count}" if count is not None else ""
        lines.append(f"- {tool}: {status} | raw: {raw_path}{count_part}")
    return "\n".join(lines)

def build_report_txt(file: Path, lang: str, entries: List[Tuple[str, str, Path, str]]) -> str:
    # Summary
    txt = []
    txt.append("===== SUMMARY =====")
    txt.append(build_summary(file, lang, entries))
    txt.append("")
    txt.append("===== RAW RESULTS =====")
    for tool, status, raw_path, raw_text in entries:
        txt.append(f"\n--- {tool} ({status}) ---")
        txt.append(f"RAW FILE: {raw_path}")
        if raw_text.strip():
            txt.append(raw_text)
        else:
            # load from disk if available
            if raw_path.exists():
                txt.append(raw_path.read_text(encoding="utf-8", errors="ignore"))
            else:
                txt.append("(no raw output)")
    txt.append("")  # trailing newline
    return "\n".join(txt)

# ---------- tiny utils you likely already have ----------
def _read_text(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="ignore")

def _write_text(p: Path, s: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(s, encoding="utf-8")

def _chunk_lines(text: str, lines: int, overlap: int) -> List[str]:
    arr = text.splitlines()
    n = len(arr)
    lines = max(1, lines)
    overlap = max(0, min(overlap, lines - 1))
    res, i = [], 0
    while i < n:
        j = min(i + lines, n)
        res.append("\n".join(arr[i:j]))
        if j == n: break
        i = max(j - overlap, i + 1)
    return res

def _timestamp() -> str:
    return datetime.now().strftime("%Y-%m-%d_%H-%M-%S")

def _ollama_post(payload: dict, url: str) -> str:
    """
    Calls Ollama. Tries requests if present; falls back to curl otherwise.
    Returns the 'response' (generate) or 'message.content' (chat) field.
    """
    try:
        import requests  # type: ignore
        r = requests.post(url, json=payload, timeout=180)
        r.raise_for_status()
        data = r.json()
    except Exception:
        # fallback to curl
        import json as _json
        p = subprocess.run(
            ["curl", "-s", "-X", "POST", url, "-H", "Content-Type: application/json", "-d", _json.dumps(payload)],
            capture_output=True, text=True
        )
        if p.returncode != 0:
            return f"ERROR calling Ollama: {p.stderr}"
        try:
            data = _json.loads(p.stdout)
        except Exception:
            return p.stdout

    # support both /api/generate and /api/chat style responses
    return (data.get("message", {}) or {}).get("content", data.get("response", "")).strip()

# ---------- config you can tweak ----------
OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen2.5-coder:7b-instruct")
OLLAMA_CHAT_URL = f"{OLLAMA_HOST}/api/chat"
OLLAMA_OPTIONS = {
    "num_ctx": 8192,
    "temperature": 0.2,
    "top_p": 0.9,
}
# -----------------------------------------

def _ts() -> str:
    return datetime.now().strftime("%Y-%m-%d_%H-%M-%S")

def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="ignore")

def _write(p: Path, s: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(s, encoding="utf-8")

def _chunk_text(text: str, size: int, overlap: int) -> List[str]:
    chunks, i, n = [], 0, len(text)
    size = max(1, size)
    overlap = max(0, min(overlap, size - 1))
    while i < n:
        end = min(i + size, n)
        chunks.append(text[i:end])
        if end == n: break
        i = end - overlap
    return chunks

def _ollama_chat(messages: List[Dict], *, model: str, options: Optional[Dict]=None, retries: int=3, timeout: int=120) -> str:
    payload = {"model": model, "messages": messages, "stream": False}
    if options: payload["options"] = options
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            import requests  # local import so script still runs without it if not called
            r = requests.post(OLLAMA_CHAT_URL, json=payload, timeout=timeout)
            r.raise_for_status()
            data = r.json()
            return (data.get("message") or {}).get("content", "") or data.get("response", "")
        except Exception as e:
            last_err = e
            time.sleep(1.3 * attempt)
    raise RuntimeError(f"Ollama chat failed after {retries} attempts: {last_err}")

# -----------------------------------------------------------
# 1) LLM review of a single code file (chunked) → LLMReview_...
# -----------------------------------------------------------
def llm_review_file_chat(
    original_file: Path,
    outdir: Path,
    *,
    model: str = OLLAMA_MODEL,
    chunk_chars: int = 4000,
    chunk_overlap: int = 300,
) -> Path:
    """
    Splits file into char-based chunks, reviews each with Qwen via /api/chat,
    then synthesizes one final TXT:
      LLMReview_<timestamp>_<filename>.txt
    The review includes: file:line (when referenced in the snippet), critical code snippets, and fix suggestions.
    """
    fname = Path(original_file).name
    code = _read(Path(original_file))
    chunks = _chunk_text(code, chunk_chars, chunk_overlap)

    system_prompt = """You are a senior code reviewer. Be concise and highly actionable.
Priorities: SECURITY, correctness & exceptions, performance/memory, maintainability/docs.
For each chunk, produce Markdown with:
- Critical issues (include file:line if possible, or quote the exact snippet)
- Fix snippets (minimal unified diff or code blocks)
- Edge cases/exception handling gaps
- Tests to add (pytest/gtest/JUnit style)"""

    per_chunk_results: List[str] = []
    total = len(chunks)
    for i, ch in enumerate(chunks, 1):
        print(f"   [LLM] {fname} — chunk {i}/{total}")
        user_prompt = textwrap.dedent(f"""
        File: {fname}
        Chunk {i} of {total}
        Code:
        ```code
        {ch}
        ```
        Review the chunk with specific references, concrete fixes, and tests.
        """).strip()
        msg = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        per_chunk_results.append(_ollama_chat(msg, model=model, options=OLLAMA_OPTIONS))

    # Synthesis
    print(f"   [LLM] Synthesizing final review for {fname}")
    synth_system = "You consolidate partial chunk reviews into a single, prioritized report."
    synth_user = textwrap.dedent(f"""
    Consolidate the following chunk reviews for file {fname} into one report with sections:
    1) Executive Summary
    2) High Priority (security/correctness first; include references)
    3) Medium Priority
    4) Low Priority / Cleanups
    5) Fix Snippets (grouped; unified diffs or minimal code)
    6) Tests to Add
    7) Checklist to pass CI

    Chunk Reviews (as Markdown list items):
    {json.dumps(per_chunk_results, ensure_ascii=False)}
    """).strip()
    final = _ollama_chat(
        [{"role": "system", "content": synth_system},
         {"role": "user", "content": synth_user}],
        model=model,
        options=OLLAMA_OPTIONS
    )

    out_path = Path(outdir) / f"LLMReview_{_ts()}_{fname}.txt"
    _write(out_path, final or "(no LLM output)")
    print(f"   📄 LLM review saved: {out_path}")
    return out_path

# ------------------------------------------------------------------------
# 2) Combine local TXT summary + LLM TXT → CombinedReview_<timestamp>_...
# ------------------------------------------------------------------------
def combine_local_and_llm_reports_chat(
    original_file: Path,
    local_summary_path: Path,
    llm_review_path: Path,
    outdir: Path,
    *,
    model: str = OLLAMA_MODEL,
) -> Path:
    """
    Merges your local static-review TXT and the LLM review TXT into a single
    prioritized report with sections:
      Overview, High, Medium, Low, Checklist
    Writes: CombinedReview_<timestamp>_<filename>.txt
    """
    fname = Path(original_file).name
    local_text = _read(Path(local_summary_path))
    llm_text = _read(Path(llm_review_path))

    system_prompt = "You are a principal engineer producing a concise, prioritized review plan."
    user_prompt = textwrap.dedent(f"""
    File: {fname}

    LOCAL STATIC REVIEW:
    ----
    {local_text}
    ----

    LLM REVIEW:
    ----
    {llm_text}
    ----

    Produce a single report with:
    - Overview (brief bullets)
    - High Priority (security/correctness/exceptions first; add file:line when present)
    - Medium Priority
    - Low Priority / Cleanups
    - Short CI Checklist
    Merge duplicates and keep it crisp and actionable.
    """).strip()

    combined = _ollama_chat(
        [{"role": "system", "content": system_prompt},
         {"role": "user", "content": user_prompt}],
        model=model,
        options=OLLAMA_OPTIONS
    )

    out_path = Path(outdir) / f"CombinedReview_{_ts()}_{fname}.txt"
    _write(out_path, combined or "(no LLM output)")
    print(f"   📄 Combined review saved: {out_path}")
    return out_path


# ---------------- Main driver ----------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="CodeToReview", help="Folder to scan (default: CodeToReview)")
    ap.add_argument("--outdir", default="reports", help="Where to write reports (default: reports)")
    args = ap.parse_args()

    root = Path(args.root).resolve()
    outdir = Path(args.outdir).resolve()
    raw_root = outdir / "raw"
    raw_root.mkdir(parents=True, exist_ok=True)

    if not root.exists():
        print(f"❌ Root folder not found: {root}", file=sys.stderr)
        sys.exit(1)

    files = discover_supported_files(root)
    if not files:
        print("No supported files found.")
        sys.exit(0)

    # Queue list
    print("🔎 Detected files to review:")
    for i, f in enumerate(files, 1):
        lang = detect_language(f) or "unknown"
        print(f"  {i}. {f}  [{lang}]")
    print(f"\nTotal files queued: {len(files)}\n")

    # Process each file
    for idx, file in enumerate(files, 1):
        lang = detect_language(file)
        if not lang:
            print(f"({idx}/{len(files)}) Skipping unsupported file: {file}")
            continue

        print(f"\n▶️  ({idx}/{len(files)}) Beginning review for: {file}  (detected as {lang})")

        # Build tool list (to show step counts)
        planned_tools: List[str] = []
        if lang == "python":
            planned_tools = ["ruff", "bandit", "pip-audit", "mypy", "radon"]
        elif lang == "cpp":
            planned_tools = ["clang-tidy", "cppcheck"]
        elif lang == "c":
            planned_tools = ["clang-tidy", "cppcheck"]
        elif lang == "php":
            planned_tools = ["phpstan", "psalm", "phpcs", "phpmd"]
        elif lang == "java":
            planned_tools = ["pmd", "spotbugs", "findsecbugs"]
        elif lang == "js":
            planned_tools = ["eslint", "tsc"]
        elif lang == "web":
            # Will run only applicable (htmlhint for html, stylelint for css/scss)
            ext = file.suffix.lower()
            if ext in {".html", ".htm"}:
                planned_tools = ["htmlhint"]
            elif ext in {".css", ".scss"}:
                planned_tools = ["stylelint"]
            else:
                planned_tools = []
        elif lang == "sql":
            planned_tools = ["sqlfluff"]

        total_steps = len(planned_tools) if planned_tools else 1

        # Create per-file raw directory
        raw_dir = raw_root / file.stem
        raw_dir.mkdir(parents=True, exist_ok=True)

        # Run checks with progress
        entries: List[Tuple[str, str, Path, str]] = []
        step_no = 0

        def step_print(tool_name: str, pre: bool):
            nonlocal step_no
            if pre:
                step_no += 1
                print(f"   Step {step_no}/{total_steps}: running {tool_name} …", end="", flush=True)
            else:
                print(" ✓ done")

        if lang == "python":
            for tool in ["ruff", "bandit", "pip-audit", "mypy", "radon"]:
                step_print(tool, pre=True)
                new_entries = run_python(file, root, raw_dir)
                # Keep only the just-ran tool's tuple (it always returns all; filter)
                entries.extend([e for e in new_entries if e[0] == tool])
                step_print(tool, pre=False)

        elif lang == "cpp":
            for tool in ["clang-tidy", "cppcheck"]:
                step_print(tool, pre=True)
                new_entries = run_cpp(file, raw_dir)
                entries.extend([e for e in new_entries if e[0] == tool])
                step_print(tool, pre=False)

        elif lang == "c":
            for tool in ["clang-tidy", "cppcheck"]:
                step_print(tool, pre=True)
                new_entries = run_c(file, raw_dir)
                entries.extend([e for e in new_entries if e[0] == tool])
                step_print(tool, pre=False)

        elif lang == "php":
            for tool in ["phpstan", "psalm", "phpcs", "phpmd"]:
                step_print(tool, pre=True)
                new_entries = run_php(file, raw_dir)
                entries.extend([e for e in new_entries if e[0] == tool])
                step_print(tool, pre=False)

        elif lang == "java":
            for tool in ["pmd", "spotbugs", "findsecbugs"]:
                step_print(tool, pre=True)
                new_entries = run_java(file, root, raw_dir)
                entries.extend([e for e in new_entries if e[0] == tool])
                step_print(tool, pre=False)

        elif lang == "js":
            for tool in ["eslint", "tsc"]:
                step_print(tool, pre=True)
                new_entries = run_js(file, raw_dir)
                entries.extend([e for e in new_entries if e[0] == tool])
                step_print(tool, pre=False)

        elif lang == "web":
            ext = file.suffix.lower()
            chosen = ["htmlhint"] if ext in {".html", ".htm"} else (["stylelint"] if ext in {".css", ".scss"} else [])
            total_steps = len(chosen) or 1
            step_no = 0
            for tool in chosen:
                step_print(tool, pre=True)
                new_entries = run_web(file, raw_dir)
                entries.extend([e for e in new_entries if e[0] == tool])
                step_print(tool, pre=False)

        elif lang == "sql":
            for tool in ["sqlfluff"]:
                step_print(tool, pre=True)
                new_entries = run_sql(file, raw_dir)
                entries.extend([e for e in new_entries if e[0] == tool])
                step_print(tool, pre=False)

        # Write TXT report
        report_path = outdir / f"{file.stem}.txt"
        report_txt = build_report_txt(file, lang, entries)
        write_text(report_path, report_txt)
        print(f"   📄 Report written: {report_path}")

        report_path = write_report_and_cleanup(
            original_file=file,
            report_text=report_txt,
            outdir=outdir,         # e.g., Path("reports")
            raw_dir=raw_dir,       # e.g., reports/raw/<file_stem>
            prefix="Review",       # optional
            cleanup=True           # set False if you want to keep raw outputs
        )

        # After creating your local TXT report for `file`:
        llm_path = llm_review_file_chat(
            original_file=file,
            outdir=Path("reports"),
            model="qwen2.5-coder:3b-instruct",  # same model as your working script
            chunk_chars=4000,
            chunk_overlap=300,
        )

        combined_path = combine_local_and_llm_reports_chat(
            original_file=file,
            local_summary_path=report_path,  # your local TXT
            llm_review_path=llm_path,
            outdir=Path("reports"),
            model="qwen2.5-coder:3b-instruct",
        )



    print("\n✅ All done.")

def write_report_and_cleanup(
    original_file: Path,
    report_text: str,
    outdir: Path,
    raw_dir: Path,
    prefix: str = "Review",
    cleanup: bool = True,
    timestamp: str | None = None,
) -> Path:
    """
    Write a timestamped TXT report and (optionally) delete the raw data directory.

    Args:
        original_file: Path to the source code file that was reviewed.
        report_text:   Full text to write into the report (Summary + Raw results).
        outdir:        Directory where the .txt report should be written.
        raw_dir:       Directory containing raw tool outputs for this file (will be deleted if cleanup=True).
        prefix:        Filename prefix, defaults to 'Review'.
        cleanup:       If True, remove raw_dir after writing the report.
        timestamp:     If provided, use this timestamp string; otherwise current local time is used.

    Returns:
        Path to the written report file.
    """
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    if timestamp is None:
        timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")

    report_name = f"{prefix}_{timestamp}_{Path(original_file).name}.txt"
    report_path = outdir / report_name

    report_path.write_text(report_text, encoding="utf-8")
    print(f"📄 Report written: {report_path}")

    if cleanup:
        try:
            if raw_dir and Path(raw_dir).exists():
                shutil.rmtree(raw_dir)
                print(f"🧹 Deleted raw data dir: {raw_dir}")
        except Exception as e:
            print(f"⚠️  Could not delete raw data dir '{raw_dir}': {e}")

    return report_path

if __name__ == "__main__":
    main()
