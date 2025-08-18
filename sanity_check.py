#!/usr/bin/env python3
import argparse, json, os, sys, re
from collections import Counter
import pandas as pd

def warn(msg): print(f"[WARN] {msg}")
def info(msg): print(f"[INFO] {msg}")
def err(msg):  print(f"[ERROR] {msg}")

def validate_labels(labels_path, min_labels=5, max_desc_len=200):
    if not os.path.isfile(labels_path):
        err(f"labels_json not found: {labels_path}")
        return False, None, None

    try:
        with open(labels_path, "r", encoding="utf-8") as f:
            items = json.load(f)
    except Exception as e:
        err(f"Invalid JSON in {labels_path}: {e}")
        return False, None, None

    if not isinstance(items, list) or len(items) == 0:
        err("labels_json must be a non-empty JSON array.")
        return False, None, None

    ok = True
    names = []
    descs = []
    for i, x in enumerate(items):
        if not isinstance(x, dict):
            err(f"Label #{i} is not an object.")
            ok = False
            continue
        name = x.get("name")
        if not name or not isinstance(name, str) or not name.strip():
            err(f"Label #{i} missing/empty 'name'.")
            ok = False
        else:
            names.append(name.strip())

        desc = x.get("desc", name or "")
        if not isinstance(desc, str):
            err(f"Label #{i} 'desc' must be a string if provided.")
            ok = False
        else:
            desc = desc.strip()
            descs.append(desc)
            if len(desc) == 0:
                warn(f"Label '{name}' has empty 'desc' (using name is better than empty).")
            if len(desc) > max_desc_len:
                warn(f"Label '{name}' desc is long ({len(desc)} chars). Consider <= {max_desc_len}.")

        # basic character sanity
        if name and ("\n" in name or "\t" in name):
            warn(f"Label '{name}' contains newline/tab characters; consider removing.")

    # duplicates
    dup_names = [k for k, c in Counter(names).items() if c > 1]
    if dup_names:
        err(f"Duplicate label names found: {dup_names}")
        ok = False

    if len(names) < min_labels:
        warn(f"Only {len(names)} labels. Consider at least {min_labels}+ for coverage.")

    info(f"Labels OK={ok}. Count={len(names)}. Example: {names[:5]}")
    return ok, names, descs

def validate_csv(csv_path, text_cols, sample_rows=5):
    if not os.path.isfile(csv_path):
        err(f"in_csv not found: {csv_path}")
        return False, None

    try:
        df = pd.read_csv(csv_path)
    except Exception as e:
        err(f"Failed to read CSV: {e}")
        return False, None

    ok = True
    missing = [c for c in text_cols if c not in df.columns]
    if missing:
        err(f"Missing required text_cols in CSV: {missing}")
        ok = False

    info(f"CSV rows={len(df)}, cols={len(df.columns)}")
    # Build combined text to find empties
    def build_text(row):
        parts = []
        for c in text_cols:
            v = str(row.get(c, "")).strip()
            if v and v.lower() not in ("nan", "none"):
                parts.append(v)
        return " | ".join(parts).replace("\n"," ").replace("\t"," ").strip()

    if ok:
        texts = df[text_cols].fillna("").astype(str)
        combined = (texts.apply(lambda r: " | ".join([v.strip() for v in r.values if v.strip()]), axis=1)
                          .str.replace(r"[\n\t]+", " ", regex=True)
                          .str.strip())
        empty_mask = combined.eq("")
        empty_count = int(empty_mask.sum())
        if empty_count > 0:
            warn(f"{empty_count} rows have EMPTY combined text. They will be skipped or produce null outputs.")
            # show a few examples
            idxs = list(df.index[empty_mask])[:sample_rows]
            if idxs:
                warn(f"First empty rows: {idxs}")

        # show a few non-empty samples
        info("Sample combined texts:")
        shown = 0
        for i, txt in enumerate(combined.head(20)):
            if txt:
                print(f"  [{i}] {txt[:160]}{'...' if len(txt)>160 else ''}")
                shown += 1
                if shown >= sample_rows:
                    break
        if shown == 0:
            warn("No non-empty combined texts found in the first 20 rows.")

    return ok, df

def check_topk(topk, label_count):
    if topk <= 0:
        warn(f"topk={topk} is non-positive. Setting to 1 in your classifier is recommended.")
    if label_count and topk > label_count:
        warn(f"topk={topk} > number of labels ({label_count}). It will be clamped at runtime.")

def check_device(device):
    info(f"Requested device: {device}")
    if device.startswith("cuda"):
        try:
            import torch
            if not torch.cuda.is_available():
                warn("CUDA not available. The script will fall back to CPU if not handled.")
            else:
                info(f"CUDA available. GPU count: {torch.cuda.device_count()}")
        except Exception as e:
            warn(f"Could not import torch to verify CUDA: {e}")

def tiny_smoke_test(model_id, device, sample_text, candidate_labels):
    """
    Optional: run a 1-row, few-label zero-shot to ensure model loads.
    """
    try:
        from transformers import pipeline
    except Exception as e:
        warn(f"Transformers not installed or import failed: {e}")
        return False

    info(f"Smoke test: loading model '{model_id}' (this may download once).")
    try:
        z = pipeline(
            "zero-shot-classification",
            model=model_id,
            device=0 if device.startswith("cuda") else -1
        )
        res = z(sample_text, candidate_labels=candidate_labels, multi_label=True)
        print("[SMOKE TEST RESULT]")
        for lbl, sc in list(zip(res["labels"], res["scores"]))[:5]:
            print(f"  {lbl:40s}  {sc:.3f}")
        return True
    except Exception as e:
        err(f"Smoke test failed: {e}")
        return False

def main():
    ap = argparse.ArgumentParser(description="Sanity check for business classification inputs")
    ap.add_argument("--in_csv", required=True, help="Input CSV path")
    ap.add_argument("--labels_json", required=True, help="Labels JSON path")
    ap.add_argument("--text_cols", required=True, nargs="+", help="Columns to concatenate")
    ap.add_argument("--topk", type=int, default=6, help="Top-K for verification stage")
    ap.add_argument("--device", default="cpu", help='cpu or cuda:0')
    ap.add_argument("--run_smoke_test", action="store_true",
                    help="Run tiny zero-shot test with joeddav/xlm-roberta-large-xnli")
    args = ap.parse_args()

    ok_labels, names, descs = validate_labels(args.labels_json)
    ok_csv, df = validate_csv(args.in_csv, args.text_cols)
    check_topk(args.topk, len(names) if names else None)
    check_device(args.device)

    overall_ok = ok_labels and ok_csv
    if not overall_ok:
        err("Sanity check FAILED. Please fix the above issues and re-run.")
        sys.exit(1)

    info("Sanity check PASSED for files/columns.")

    if args.run_smoke_test:
        # pick a non-empty row for the test
        sample_text = ""
        if df is not None:
            for _, row in df.head(50).iterrows():
                txt = " | ".join([str(row.get(c, "")).strip() for c in args.text_cols if str(row.get(c,"")).strip()])
                if txt.strip():
                    sample_text = txt.strip()
                    break
        if not sample_text:
            warn("No non-empty sample text found for smoke test; using a placeholder.")
            sample_text = "Passenger bus transport and heavy equipment rental in UAE."

        # take up to 6 labels for the quick test
        cand = names[:6] if names else ["Transportation & Logistics", "General Trading"]
        ok = tiny_smoke_test("joeddav/xlm-roberta-large-xnli", args.device, sample_text, cand)
        if not ok:
            err("Smoke test failed; fix the error above (model download/auth, network, or GPU setup).")
            sys.exit(2)
        info("Smoke test succeeded.")

    print("\nAll good. You can proceed to run classify_business.py.")

if __name__ == "__main__":
    main()
