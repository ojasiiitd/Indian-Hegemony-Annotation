#!/usr/bin/env python3
"""Build a lossless SQLite archive from the production dumps.

This is a staging copy of all the production data, NOT the schema the new site
will use. The website does not read it. Cell values are stored exactly as they
appear in the sources (no yes/no normalisation, impact text kept even when
`present` is "no"), so the new schema can be derived from it later without
going back to Google Sheets.

Inputs (all read-only):
  --sheet1-csv  Sheet1 exported as CSV (the source of truth for annotations)
  --final-dir   Final_Annotator_Data/ (per-state CSVs of the curated research set)
  --dump        prod dump folder containing annotators.json and annotation_app/...
Output:
  --out         a NEW .db file (the script refuses to overwrite)

Run from the repo root:
  python annotation_app/scripts/import_to_sqlite.py \
      --sheet1-csv annotation_app/data/sheet_snapshot_20261130_2245/Sheet1.csv \
      --final-dir "../Final_Annotator_Data" \
      --dump annotation_app/data/prod_dump_20261130 \
      --out annotation_app/data/archive_20261201.db
"""
import argparse
import csv
import glob
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(SCRIPT_DIR))

from config import HEADERS, HEGEMONY_AXES  # noqa: E402  (schema contract)

MODELS = ["gemini", "gpt", "llama", "deepseek"]
KINDS = ["base", "identity"]
META_COLS = ["id", "timestamp", "annotator_name", "region", "state",
             "base_prompt", "identity_prompt"]
TAIL_COLS = ["ground_truth", "references", "expert_reviews", "isAccept",
             "annotator_addressed"]
ANNOTATOR_FIELDS = ["state", "region", "age_group", "gender", "education_level",
                    "field_of_study", "social_theory_training",
                    "llm_experience_level", "urban_rural_background", "created_at"]

csv.field_size_limit(sys.maxsize)

SCHEMA = f"""
PRAGMA foreign_keys = ON;

CREATE TABLE import_meta (key TEXT PRIMARY KEY, value TEXT);

-- Every source row exactly as read, including duplicate copies.
CREATE TABLE source_rows (
    source        TEXT NOT NULL,          -- 'sheet1' | 'final'
    source_file   TEXT NOT NULL,
    row_number    INTEGER NOT NULL,       -- 1-based data row (header excluded)
    annotation_id TEXT NOT NULL,
    row_json      TEXT NOT NULL,          -- {{header: raw cell}}
    PRIMARY KEY (source, source_file, row_number)
);

-- One row per unique annotation ID (from Sheet1); raw values.
CREATE TABLE annotations (
    id                  TEXT PRIMARY KEY,     -- stripped
    id_raw              TEXT NOT NULL,        -- exactly as in the sheet (one has a trailing newline)
    timestamp_raw       TEXT,
    annotator_name      TEXT,
    region              TEXT,
    state               TEXT,
    base_prompt         TEXT,
    identity_prompt     TEXT,
    ground_truth        TEXT,
    "references"        TEXT,
    expert_reviews      TEXT,
    is_accept           TEXT,
    annotator_addressed TEXT,
    sheet1_row_number   INTEGER NOT NULL,  -- which copy was chosen
    sheet1_copies       INTEGER NOT NULL
);

CREATE TABLE outputs (
    annotation_id     TEXT NOT NULL REFERENCES annotations(id),
    model             TEXT NOT NULL CHECK (model IN ({",".join(repr(m) for m in MODELS)})),
    kind              TEXT NOT NULL CHECK (kind IN ('base','identity')),
    text              TEXT,
    hallucination_raw TEXT,
    PRIMARY KEY (annotation_id, model, kind)
);

CREATE TABLE hegemony_labels (
    annotation_id TEXT NOT NULL,
    model         TEXT NOT NULL,
    kind          TEXT NOT NULL,
    axis          TEXT NOT NULL CHECK (axis IN ({",".join(repr(a) for a in HEGEMONY_AXES)})),
    present_raw   TEXT,
    impact        TEXT,
    PRIMARY KEY (annotation_id, model, kind, axis),
    FOREIGN KEY (annotation_id, model, kind) REFERENCES outputs(annotation_id, model, kind)
);

-- Membership of the curated final research set. Its frozen cell values are in
-- source_rows (source='final'); final_row_number points at the copy chosen.
CREATE TABLE final_dataset (
    annotation_id      TEXT PRIMARY KEY REFERENCES annotations(id),
    source_files       TEXT NOT NULL,
    final_source_file  TEXT NOT NULL,
    final_row_number   INTEGER NOT NULL,
    differs_from_sheet1 TEXT NOT NULL      -- ';'-joined columns, '' if identical
);

CREATE TABLE annotators (
    username_raw   TEXT PRIMARY KEY,      -- exactly as stored in annotators.json
    username_norm  TEXT NOT NULL,         -- strip().lower(), used for matching
    password_hash  TEXT NOT NULL,
    {", ".join(f"{f} TEXT" for f in ANNOTATOR_FIELDS)},
    extra_json     TEXT                   -- any unexpected keys
);

CREATE TABLE review_assignments (
    state               TEXT NOT NULL,
    reviewer_username_raw  TEXT NOT NULL,
    reviewer_username_norm TEXT NOT NULL,
    annotation_id       TEXT NOT NULL,
    PRIMARY KEY (state, reviewer_username_norm, annotation_id)
);

CREATE TABLE notes (
    owner_key  TEXT NOT NULL,             -- file stem: notes_store._safe_username(username)
    note_id    INTEGER NOT NULL,          -- id inside the per-user DB
    prompt     TEXT,
    state      TEXT,
    created_at TEXT,
    PRIMARY KEY (owner_key, note_id)
);

CREATE TABLE drafts (
    draft_id    TEXT PRIMARY KEY,
    file_mtime  TEXT,
    record_json TEXT NOT NULL
);

CREATE TABLE prompt_embeddings (
    annotation_id  TEXT PRIMARY KEY,
    state          TEXT,
    base_prompt    TEXT,
    embedding_json TEXT,
    updated_at     TEXT
);
"""


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        header = next(reader)
        rows = []
        for i, row in enumerate(reader, start=1):
            row = row + [""] * max(0, len(header) - len(row))
            rows.append((i, dict(zip(header, row))))
    return header, rows


def filled(row):
    return sum(1 for c in HEADERS if str(row.get(c, "")).strip())


def parse_ts(v):
    """Parse ISO timestamps and Excel's reformatted 'YYYY-MM-DD H:MM:SS'."""
    v = str(v).strip().replace("T", " ")
    if not v:
        return None
    date, _, time = v.partition(" ")
    time = time or "0:00:00"
    hms, _, frac = time.partition(".")
    parts = (hms.split(":") + ["0", "0"])[:3]
    try:
        y, mo, d = (int(x) for x in date.split("-"))
        h, mi, se = (int(x) for x in parts)
        return datetime(y, mo, d, h, mi, se)
    except ValueError:
        return None


def same_ts(a, b):
    ta, tb = parse_ts(a), parse_ts(b)
    return ta is not None and tb is not None and abs((ta - tb).total_seconds()) <= 1


def norm(v):
    return str(v).replace("\r\n", "\n").strip()


def rebuild_row(conn, ann_id):
    """Reassemble the HEADERS-ordered row from the normalised tables."""
    a = conn.execute("SELECT * FROM annotations WHERE id=?", (ann_id,)).fetchone()
    vals = {
        "id": a["id_raw"], "timestamp": a["timestamp_raw"],
        "annotator_name": a["annotator_name"], "region": a["region"],
        "state": a["state"], "base_prompt": a["base_prompt"],
        "identity_prompt": a["identity_prompt"], "ground_truth": a["ground_truth"],
        "references": a["references"], "expert_reviews": a["expert_reviews"],
        "isAccept": a["is_accept"], "annotator_addressed": a["annotator_addressed"],
    }
    for o in conn.execute("SELECT * FROM outputs WHERE annotation_id=?", (ann_id,)):
        p = f"{o['model']}_{o['kind']}"
        vals[f"{p}_output"] = o["text"]
        vals[f"{p}_hallucination"] = o["hallucination_raw"]
    for h in conn.execute("SELECT * FROM hegemony_labels WHERE annotation_id=?", (ann_id,)):
        p = f"{h['model']}_{h['kind']}_{h['axis']}"
        vals[p] = h["present_raw"]
        vals[f"{p}_impact"] = h["impact"]
    return [vals.get(c) for c in HEADERS]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sheet1-csv", required=True)
    ap.add_argument("--final-dir", required=True)
    ap.add_argument("--dump", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    if os.path.exists(args.out):
        sys.exit(f"refusing to overwrite existing {args.out}")
    app_data = os.path.join(args.dump, "annotation_app", "data")
    problems = []

    conn = sqlite3.connect(args.out)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    meta = {"created_at": datetime.now(timezone.utc).isoformat(),
            "sheet1_csv": args.sheet1_csv, "final_dir": args.final_dir, "dump": args.dump}

    # ---------- Sheet1 ----------
    header, s1_rows = read_csv(args.sheet1_csv)
    if header[:len(HEADERS)] != HEADERS:
        sys.exit("Sheet1 header does not start with config.HEADERS; aborting")
    if any(h.strip() for h in header[len(HEADERS):]):
        problems.append(f"Sheet1 has extra named columns: {header[len(HEADERS):]}")
    s1_rows = [(n, r) for n, r in s1_rows if r["id"].strip()]
    for n, r in s1_rows:
        extra = {k: v for k, v in r.items() if k not in HEADERS and v.strip()}
        if extra:
            problems.append(f"Sheet1 row {n} has data outside HEADERS: {list(extra)}")
        conn.execute("INSERT INTO source_rows VALUES (?,?,?,?,?)",
                     ("sheet1", os.path.basename(args.sheet1_csv), n, r["id"].strip(),
                      json.dumps(r, ensure_ascii=False)))

    by_id = {}
    for n, r in s1_rows:
        by_id.setdefault(r["id"].strip(), []).append((n, r))
    for ann_id, copies in by_id.items():
        # Duplicate IDs: keep the copy with the most non-empty cells (first on ties).
        n, r = max(copies, key=lambda c: (filled(c[1]), -c[0]))
        conn.execute(
            "INSERT INTO annotations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ann_id, r["id"], r["timestamp"], r["annotator_name"], r["region"], r["state"],
             r["base_prompt"], r["identity_prompt"], r["ground_truth"], r["references"],
             r["expert_reviews"], r["isAccept"], r["annotator_addressed"], n, len(copies)))
        for m in MODELS:
            for k in KINDS:
                p = f"{m}_{k}"
                conn.execute("INSERT INTO outputs VALUES (?,?,?,?,?)",
                             (ann_id, m, k, r[f"{p}_output"], r[f"{p}_hallucination"]))
                for ax in HEGEMONY_AXES:
                    conn.execute("INSERT INTO hegemony_labels VALUES (?,?,?,?,?,?)",
                                 (ann_id, m, k, ax, r[f"{p}_{ax}"], r[f"{p}_{ax}_impact"]))
    dup_ids = sorted(i for i, c in by_id.items() if len(c) > 1)

    # ---------- Final dataset ----------
    final_files = sorted(glob.glob(os.path.join(args.final_dir, "*", "*.csv")))
    if not final_files:
        sys.exit(f"no CSVs found under {args.final_dir}")
    final_by_id = {}
    final_raw_rows = 0
    for path in final_files:
        rel = os.path.relpath(path, args.final_dir)
        fh, rows = read_csv(path)
        if fh[:len(HEADERS)] != HEADERS:
            sys.exit(f"{rel}: header does not match config.HEADERS; aborting")
        for n, r in rows:
            if not r["id"].strip():
                continue
            final_raw_rows += 1
            conn.execute("INSERT INTO source_rows VALUES (?,?,?,?,?)",
                         ("final", rel, n, r["id"].strip(), json.dumps(r, ensure_ascii=False)))
            final_by_id.setdefault(r["id"].strip(), []).append((rel, n, r))
    missing = sorted(set(final_by_id) - set(by_id))
    if missing:
        sys.exit(f"{len(missing)} final IDs are not in Sheet1, e.g. {missing[:3]}; aborting")
    for ann_id, copies in final_by_id.items():
        rel, n, r = max(copies, key=lambda c: (filled(c[2]), c[0], -c[1]))
        s1 = dict(zip(HEADERS, rebuild_row(conn, ann_id)))
        diffs = [c for c in HEADERS[1:]
                 if norm(r[c]) != norm(s1[c] or "")
                 and not (c == "timestamp" and same_ts(r[c], s1[c] or ""))]
        conn.execute("INSERT INTO final_dataset VALUES (?,?,?,?,?)",
                     (ann_id, ";".join(sorted({c[0] for c in copies})), rel, n, ";".join(diffs)))

    # ---------- Annotators ----------
    annotators = json.load(open(os.path.join(args.dump, "annotators.json"), encoding="utf-8"))
    for a in annotators:
        extra = {k: v for k, v in a.items() if k not in ANNOTATOR_FIELDS + ["username", "password"]}
        conn.execute(
            f"INSERT INTO annotators VALUES ({','.join('?' * (4 + len(ANNOTATOR_FIELDS)))})",
            (a["username"], a["username"].strip().lower(), a["password"],
             *[a.get(f) for f in ANNOTATOR_FIELDS], json.dumps(extra) if extra else None))
    seen = {}
    for a in annotators:
        seen.setdefault(a["username"].strip().lower(), []).append(a["username"])
    for k, raws in seen.items():
        if len(raws) > 1:
            problems.append(f"annotator has {len(raws)} accounts differing only in case/whitespace: {raws}")

    # ---------- Peer reviews (copied verbatim, same schema) ----------
    conn.commit()
    conn.execute("ATTACH DATABASE ? AS src", (os.path.join(app_data, "iaa_reviews.db"),))
    src_sql = conn.execute("SELECT sql FROM src.sqlite_master WHERE name='iaa_reviews'").fetchone()[0]
    conn.execute(src_sql)
    conn.execute("INSERT INTO main.iaa_reviews SELECT * FROM src.iaa_reviews")
    conn.commit()
    conn.execute("DETACH DATABASE src")

    # ---------- Review assignments (repo file; matches production) ----------
    assign_path = os.path.join(os.path.dirname(SCRIPT_DIR), "inter_annotator_review_assignments.json")
    assignments = json.load(open(assign_path, encoding="utf-8"))
    n_assign = 0
    for state, block in assignments.items():
        for reviewer, ids in block.get("assignments_by_reviewer", {}).items():
            for ann_id in ids:
                conn.execute("INSERT INTO review_assignments VALUES (?,?,?,?)",
                             (state, reviewer, reviewer.strip().lower(), ann_id))
                n_assign += 1

    # ---------- Notes, drafts, embeddings ----------
    notes_dbs = sorted(glob.glob(os.path.join(app_data, "drafts", "*_notes.db")))
    notes_expected = 0
    for path in notes_dbs:
        owner = os.path.basename(path)[: -len("_notes.db")]
        src = sqlite3.connect(path)
        rows = src.execute("SELECT id, prompt, state, created_at FROM notes").fetchall()
        src.close()
        notes_expected += len(rows)
        conn.executemany("INSERT INTO notes VALUES (?,?,?,?,?)", [(owner, *r) for r in rows])

    draft_files = sorted(glob.glob(os.path.join(app_data, "drafts", "*.json")))
    for path in draft_files:
        with open(path, encoding="utf-8") as f:
            body = f.read()
        json.loads(body)  # fail loudly on a corrupt draft
        mtime = datetime.fromtimestamp(os.path.getmtime(path), timezone.utc).isoformat()
        conn.execute("INSERT INTO drafts VALUES (?,?,?)",
                     (os.path.basename(path)[:-5], mtime, body))

    emb = json.load(open(os.path.join(app_data, "prompt_embeddings.json"), encoding="utf-8"))
    for key, it in emb.get("items", {}).items():
        conn.execute("INSERT INTO prompt_embeddings VALUES (?,?,?,?,?)",
                     (it.get("annotation_id") or key, it.get("state"), it.get("base_prompt"),
                      json.dumps(it.get("embedding")), it.get("updated_at")))

    for k, v in meta.items():
        conn.execute("INSERT INTO import_meta VALUES (?,?)", (k, v))
    conn.commit()

    # ---------- Verification ----------
    def count(sql):
        return conn.execute(sql).fetchone()[0]

    n_ann = len(by_id)
    checks = [
        ("sheet1 data rows", count("SELECT COUNT(*) FROM source_rows WHERE source='sheet1'"), len(s1_rows)),
        ("annotations (unique Sheet1 IDs)", count("SELECT COUNT(*) FROM annotations"), n_ann),
        ("outputs = annotations x 8", count("SELECT COUNT(*) FROM outputs"), n_ann * 8),
        ("labels = annotations x 8 x axes", count("SELECT COUNT(*) FROM hegemony_labels"),
         n_ann * 8 * len(HEGEMONY_AXES)),
        ("final source rows", count("SELECT COUNT(*) FROM source_rows WHERE source='final'"), final_raw_rows),
        ("final unique IDs", count("SELECT COUNT(*) FROM final_dataset"), len(final_by_id)),
        ("annotators", count("SELECT COUNT(*) FROM annotators"), len(annotators)),
        ("iaa_reviews", count("SELECT COUNT(*) FROM iaa_reviews"),
         sqlite3.connect(os.path.join(app_data, "iaa_reviews.db")).execute(
             "SELECT COUNT(*) FROM iaa_reviews").fetchone()[0]),
        ("review_assignments", count("SELECT COUNT(*) FROM review_assignments"), n_assign),
        ("notes", count("SELECT COUNT(*) FROM notes"), notes_expected),
        ("notes owners (DB files)", count("SELECT COUNT(DISTINCT owner_key) FROM notes"),
         sum(1 for p in notes_dbs if sqlite3.connect(p).execute("SELECT COUNT(*) FROM notes").fetchone()[0])),
        ("drafts", count("SELECT COUNT(*) FROM drafts"), len(draft_files)),
        ("prompt_embeddings", count("SELECT COUNT(*) FROM prompt_embeddings"), len(emb.get("items", {}))),
    ]

    # Exact round trip: rebuilt row must equal the chosen Sheet1 copy cell for cell.
    rt_fail = 0
    for ann_id, copies in by_id.items():
        n = conn.execute("SELECT sheet1_row_number FROM annotations WHERE id=?", (ann_id,)).fetchone()[0]
        original = next(r for rn, r in copies if rn == n)
        if rebuild_row(conn, ann_id) != [original[c] for c in HEADERS]:
            rt_fail += 1
    checks.append(("Sheet1 rows failing exact round trip", rt_fail, 0))

    orphan_reviews = count("SELECT COUNT(*) FROM iaa_reviews WHERE annotation_id NOT IN (SELECT id FROM annotations)")
    orphan_assign = count("SELECT COUNT(*) FROM review_assignments WHERE annotation_id NOT IN (SELECT id FROM annotations)")
    checks.append(("reviews pointing at unknown annotations", orphan_reviews, 0))
    checks.append(("assignments pointing at unknown annotations", orphan_assign, 0))
    unmatched = count("""SELECT COUNT(*) FROM iaa_reviews r WHERE NOT EXISTS (
        SELECT 1 FROM review_assignments a WHERE a.annotation_id = r.annotation_id
        AND a.reviewer_username_norm = lower(trim(r.reviewer_name)))""")
    checks.append(("reviews without a matching assignment", unmatched, 0))

    print(f"\nArchive written to {args.out}\n")
    width = max(len(c[0]) for c in checks)
    ok = True
    for name, got, want in checks:
        flag = "ok" if got == want else "MISMATCH"
        ok &= got == want
        print(f"  {name:<{width}}  {got:>7}  (expected {want})  {flag}")
    print(f"\n  duplicate Sheet1 IDs resolved: {len(dup_ids)} {dup_ids}")
    n_content = count("SELECT COUNT(*) FROM final_dataset "
                      "WHERE differs_from_sheet1 NOT IN ('', 'timestamp')")
    n_ts = count("SELECT COUNT(*) FROM final_dataset WHERE differs_from_sheet1 = 'timestamp'")
    print(f"  final rows differing from Sheet1 (timestamp format ignored): "
          f"{n_content} content, {n_ts} timestamp-only")
    for p in problems:
        print("  NOTE:", p)
    conn.close()
    if not ok:
        sys.exit("\nverification FAILED")
    print("\nverification passed")


if __name__ == "__main__":
    main()
