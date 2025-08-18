#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import argparse, json, sys, re
from typing import List, Tuple
import numpy as np
import pandas as pd
from tqdm import tqdm

from sentence_transformers import SentenceTransformer, CrossEncoder
from rapidfuzz import fuzz

# -----------------------------
# Helper: build input text from row, no normalization
# -----------------------------
def build_text_from_named_cols(row: pd.Series, cols: List[str]) -> str:
    parts = []
    for c in cols:
        v = row.get(c, "")
        v = "" if pd.isna(v) else str(v)
        if v.strip():
            parts.append(v.strip())
    return " | ".join(parts).strip()

def build_text_from_longest_cell(row: pd.Series) -> str:
    texts = []
    for x in row.tolist():
        t = "" if pd.isna(x) else str(x)
        if t.strip():
            texts.append(t.strip())
    return max(texts, key=len) if texts else ""

# -----------------------------
# Stage B: Cross-Encoder reranker (accurate)
# -----------------------------
def load_cross_encoder(device_str: str):
    device = 0 if device_str.startswith("cuda") else None
    return CrossEncoder("cross-encoder/nli-deberta-v3-base", device=device)

def rerank_with_cross_encoder(ce: CrossEncoder, text: str, cand_labels: List[str]) -> Tuple[List[str], List[float]]:
    if not cand_labels:
        return [], []
    pairs = [(text, f"This text is about {lbl}.") for lbl in cand_labels]
    logits = ce.predict(pairs)  # (K,3): contradiction, neutral, entailment
    logits = np.asarray(logits, dtype=np.float32)
    # stable softmax
    logits -= logits.max(axis=1, keepdims=True)
    probs = np.exp(logits) / np.exp(logits).sum(axis=1, keepdims=True)
    entail = probs[:, 2]
    order = np.argsort(-entail)
    labels_sorted = [cand_labels[i] for i in order]
    scores_sorted = [float(entail[i]) for i in order]
    return labels_sorted, scores_sorted

# -----------------------------
# Post-step: rule & fuzzy boosts (no normalization)
# -----------------------------
RULES = [
    {"pattern": r"retail sale.*\b(computer|laptop|desktop|printer|it equipment)\b", "label": "Computer Trading", "boost": 0.45},
    {"pattern": r"\b(building|buildings)\s+maintenance|\bannual maintenance\b", "label": "Building Maintenance (General)", "boost": 0.40},
    {"pattern": r"\b(cctv|surveillance|access control|security systems)\b", "label": "CCTV & Security Systems Trading", "boost": 0.40},
    {"pattern": r"\b(stationery|office supplies|toner|cartridge|paper reams)\b", "label": "Stationery & Office Supplies Trading", "boost": 0.35},
    {"pattern": r"\b(sim( card)?s?|recharge|top[- ]?up)\b", "label": "SIM Cards Trading", "boost": 0.35},
    {"pattern": r"\b(mobile phones?|gsm|smartphones?)\b", "label": "Mobile Phones Repair & Accessories", "boost": 0.30},
]

AR_RULES = [
    {"pattern": r"\bكمبيوتر|حاسوب|لاب.?توب|طابعة\b", "label": "Computer Trading", "boost": 0.45},
    {"pattern": r"\bصيانة.?مبان|صيانة\b", "label": "Building Maintenance (General)", "boost": 0.40},
    {"pattern": r"\bكاميرات.?مراقبة|تحكم.?دخول\b", "label": "CCTV & Security Systems Trading", "boost": 0.40},
]

FUZZ_CANDS = [
    "Computer Trading", "Building Maintenance (General)", "CCTV & Security Systems Trading",
    "Stationery & Office Supplies Trading", "Mobile Phones Repair & Accessories", "Copy & Print Center"
]

def apply_rule_boosts(text: str, labels_sorted: List[str], scores_sorted: List[float]):
    score_map = {l: s for l, s in zip(labels_sorted, scores_sorted)}
    # regex rules
    for r in RULES + AR_RULES:
        if re.search(r["pattern"], text, flags=re.IGNORECASE):
            score_map[r["label"]] = max(score_map.get(r["label"], 0.0), r["boost"])
    # fuzzy token-set boosts
    for lab in FUZZ_CANDS:
        sim = fuzz.token_set_ratio(text, lab) / 100.0
        if sim >= 0.80:
            score_map[lab] = max(score_map.get(lab, 0.0), 0.35 + 0.30*(sim-0.80))
    # back to sorted lists
    items = sorted(score_map.items(), key=lambda x: -x[1])
    return [k for k,_ in items], [v for _,v in items]

# Optional parent roll-up
PARENT = {
    "Computer Trading": "Electronics & Appliances Trading",
    "Mobile Phones Repair & Accessories": "Electronics & Appliances Trading",
    "CCTV & Security Systems Trading": "IT Services & Support",
    "Stationery & Office Supplies Trading": "General Trading",
}

# -----------------------------
# Main
# -----------------------------
def main():
    ap = argparse.ArgumentParser(description="Embedding filter -> Cross-Encoder verifier with rule/fuzzy boosts (no text normalization)")
    ap.add_argument("--in_csv", required=True)
    ap.add_argument("--out_csv", required=True)
    ap.add_argument("--text_cols", nargs="+", default=None, help="If absent or missing in CSV, will use per-row longest cell")
    ap.add_argument("--labels_json", required=True)
    ap.add_argument("--topk", type=int, default=10)
    ap.add_argument("--tag_threshold", type=float, default=0.30)
    ap.add_argument("--tag_floor", type=float, default=0.02)
    ap.add_argument("--batch", type=int, default=64)
    ap.add_argument("--device", default="cpu")  # "cpu" or "cuda:0"
    ap.add_argument("--rollup_parent", action="store_true", help="Add parent categories for specific labels")
    args = ap.parse_args()

    # Load CSV
    df = pd.read_csv(args.in_csv)
    had_named_cols = True
    if not args.text_cols or any(c not in df.columns for c in args.text_cols):
        had_named_cols = False
        # we will fallback to longest-cell per row
        # keep df as-is

    # Load labels
    with open(args.labels_json, "r", encoding="utf-8") as f:
        label_items = json.load(f)
    if not isinstance(label_items, list) or len(label_items) == 0:
        raise ValueError("labels_json must be a non-empty array of {name, desc} objects.")

    label_names = []
    label_descs = []
    seen = set()
    for i, x in enumerate(label_items):
        if not isinstance(x, dict) or "name" not in x:
            raise ValueError(f"Label #{i} malformed.")
        name = str(x["name"]).strip()
        if not name or name in seen:
            raise ValueError(f"Empty or duplicate label name: {name}")
        seen.add(name)
        desc = str(x.get("desc", name)).strip() or name
        label_names.append(name)
        label_descs.append(desc)

    # Stage A: Embeddings (multilingual)
    emb_model = SentenceTransformer("paraphrase-multilingual-MiniLM-L12-v2")
    emb_labels = emb_model.encode(label_descs, batch_size=len(label_descs),
                                  normalize_embeddings=True, convert_to_numpy=True)

    # Build texts
    if had_named_cols:
        texts = [build_text_from_named_cols(row, args.text_cols) for _, row in df.iterrows()]
    else:
        texts = [build_text_from_longest_cell(row) for _, row in df.iterrows()]

    emb_texts = emb_model.encode(texts, batch_size=args.batch,
                                 normalize_embeddings=True, convert_to_numpy=True)

    # Stage B: Cross-encoder
    ce = load_cross_encoder(args.device)

    # outputs
    main_category, main_score, secondary_tags, raw_scores = [], [], [], []
    K = max(1, min(args.topk, len(label_names)))
    THR = args.tag_threshold
    FLOOR = args.tag_floor

    for i in tqdm(range(len(df)), desc="Classifying"):
        txt = (texts[i] or "").strip()
        if not txt:
            main_category.append("Uncategorized")
            main_score.append(0.0)
            secondary_tags.append("")
            raw_scores.append("EMPTY_TEXT")
            continue

        # cosine with label descriptions
        tvec = emb_texts[i:i+1]
        cos = (tvec @ emb_labels.T).flatten()
        top_idx = np.argsort(-cos)[:K]
        cand_labels = [label_names[j] for j in top_idx] if len(top_idx) else label_names[:min(10, len(label_names))]

        # verify & rank
        labels_sorted, scores_sorted = rerank_with_cross_encoder(ce, txt, cand_labels)

        # second-step: boosts (no normalization)
        labels_sorted, scores_sorted = apply_rule_boosts(txt, labels_sorted, scores_sorted)

        # choose main or abstain
        max_s = scores_sorted[0] if scores_sorted else 0.0
        if max_s < 0.05:
            main_category.append("Uncategorized")
        else:
            main_category.append(labels_sorted[0])
        main_score.append(float(max_s))

        # tags
        tags = []
        for lbl, sc in zip(labels_sorted, scores_sorted):
            if sc >= max(FLOOR, THR):
                tags.append(lbl)
                if args.rollup_parent and lbl in PARENT:
                    tags.append(PARENT[lbl])
        secondary_tags.append(", ".join(sorted(set(tags))))

        raw_scores.append("; ".join([f"{l}:{s:.3f}" for l, s in zip(labels_sorted, scores_sorted)]))

    out = df.copy()
    out["__input_text"] = texts
    out["main_category"] = main_category
    out["main_score"] = main_score
    out["secondary_tags"] = secondary_tags
    out["debug_candidate_scores"] = raw_scores
    out.to_csv(args.out_csv, index=False)
    print(f"Saved -> {args.out_csv}")

if __name__ == "__main__":
    main()
