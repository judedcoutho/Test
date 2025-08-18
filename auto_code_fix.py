#!/usr/bin/env python3
import argparse
import glob
import os
import requests
import sys
from datetime import datetime

COMMENT_STYLES = {
    ".py": {"line": "#", "bo": '"""', "bc": '"""'},
    ".cpp": {"line": "//", "bo": "/*", "bc": "*/"},
    ".cc": {"line": "//", "bo": "/*", "bc": "*/"},
    ".c": {"line": "//", "bo": "/*", "bc": "*/"},
    ".h": {"line": "//", "bo": "/*", "bc": "*/"},
    ".hpp": {"line": "//", "bo": "/*", "bc": "*/"},
    ".java": {"line": "//", "bo": "/*", "bc": "*/"},
    ".js": {"line": "//", "bo": "/*", "bc": "*/"},
}

def detect_comment_style(filename):
    ext = os.path.splitext(filename)[1].lower()
    if ext in COMMENT_STYLES:
        return COMMENT_STYLES[ext]
    raise ValueError(f"Unknown file extension '{ext}' for comment style detection")

def read_text_files(patterns):
    collected = []
    for pattern in patterns:
        for filepath in glob.glob(pattern):
            with open(filepath, "r", encoding="utf-8") as f:
                collected.append(f.read())
    return "\n\n".join(collected)

def call_ollama(host, model, prompt, input_text):
    url = f"{host}/api/generate"
    payload = {
        "model": model,
        "prompt": prompt + "\n\n" + input_text,
        "stream": False
    }
    resp = requests.post(url, json=payload)
    if resp.status_code != 200:
        raise RuntimeError(f"Ollama API call failed: {resp.status_code} {resp.text}")
    data = resp.json()
    return data.get("response", "")

def main():
    parser = argparse.ArgumentParser(description="Auto code fixer using LLM review logs.")
    parser.add_argument("code_file", help="Path to the code file to fix")
    parser.add_argument("--llm-review", nargs="+", required=True, help="Glob pattern(s) for LLM review text files")
    parser.add_argument("--combined-review", nargs="+", required=True, help="Glob pattern(s) for combined review text files")
    parser.add_argument("--model", required=True, help="Ollama model name")
    parser.add_argument("--host", default="http://localhost:11434", help="Ollama host URL")
    parser.add_argument("--out-mode", choices=["suffix", "replace"], default="suffix", help="Whether to overwrite the original file or save with suffix")
    args = parser.parse_args()

    # Detect comment style
    comment_style = detect_comment_style(args.code_file)
    print(f"[debug] ext='{os.path.splitext(args.code_file)[1]}' comment_style={comment_style}")

    # Read code file
    with open(args.code_file, "r", encoding="utf-8") as f:
        original_code = f.read()

    # Read review logs
    llm_review_text = read_text_files(args.llm_review)
    combined_review_text = read_text_files(args.combined_review)

    # Create prompt
    prompt = (
        f"You are an AI code assistant. You will be given a source code file and two code review logs.\n"
        f"Apply the suggested changes from the reviews to the code.\n"
        f"For each change you make, add a comment starting with '{comment_style['line']} AIChanged' "
        f"explaining the modification.\n"
        f"Ensure functional correctness.\n"
        f"Return the full corrected code."
    )

    combined_input = (
        f"{comment_style['bo']} BEGIN LLM REVIEW LOG {comment_style['bc']}\n"
        f"{llm_review_text}\n"
        f"{comment_style['bo']} END LLM REVIEW LOG {comment_style['bc']}\n\n"
        f"{comment_style['bo']} BEGIN COMBINED REVIEW LOG {comment_style['bc']}\n"
        f"{combined_review_text}\n"
        f"{comment_style['bo']} END COMBINED REVIEW LOG {comment_style['bc']}\n\n"
        f"{comment_style['bo']} BEGIN ORIGINAL CODE {comment_style['bc']}\n"
        f"{original_code}\n"
        f"{comment_style['bo']} END ORIGINAL CODE {comment_style['bc']}"
    )

    # Call Ollama
    fixed_code = call_ollama(args.host, args.model, prompt, combined_input)

    # Save output
    if args.out_mode == "suffix":
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_path = f"{args.code_file}.AIChanged_{timestamp}"
    else:
        out_path = args.code_file

    with open(out_path, "w", encoding="utf-8") as f:
        f.write(fixed_code)

    print(f"✅ Fixed code saved to {out_path}")

if __name__ == "__main__":
    main()
