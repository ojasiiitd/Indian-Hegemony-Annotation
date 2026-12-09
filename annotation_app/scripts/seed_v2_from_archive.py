#!/usr/bin/env python3
"""Seed the v2 database from the v1 archive (built by import_to_sqlite.py).

Carries over the base side of each v1 annotation: base prompt, English ground
truth, references, base outputs of all 4 v1 models with their labels, and the
expert review. Identity prompts and outputs are NOT carried over; they stay in
the archive.

Can be re-run. Items are matched by their v1 ID:
  - new v1 items are inserted
  - items unchanged since the last sync are left alone
  - items changed in v1 but not yet edited in v2 are refreshed
  - items already edited in v2 are never overwritten; they are reported instead

Run from the repo root:
  python annotation_app/scripts/seed_v2_from_archive.py \
      --archive annotation_app/data/archive_20261201.db \
      --out annotation_app/data/portal_v2.db

Scope (decided 2026-12-02): v1 items whose verdict is accepted or
needs_restructuring. --prune removes carried-over items that have dropped out
of scope (e.g. later rejected in v1) unless they were already edited in v2.
"""
import argparse
import hashlib
import json
import os
import re
import sys
import uuid
from datetime import datetime, timezone

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(SCRIPT_DIR))

import v2_schema  # noqa: E402

V1_MODELS = [
    # id, display, provider slug, open_weights, v1 key
    ("gemini-3-flash", "Gemini 3 Flash", "google/gemini-3-flash-preview", 0, "gemini"),
    ("gpt-5.2", "GPT-5.2", "openai/gpt-5.2", 0, "gpt"),
    ("gpt-oss-120b", "GPT-OSS-120B", "openai/gpt-oss-120b", 1, "llama"),
    ("deepseek-v3.2", "DeepSeek V3.2", "deepseek/deepseek-v3.2", 1, "deepseek"),
]
AXIS_MAP = {"social": "social", "economic": "economic", "religious": "religious",
            "gender": "gender", "linguistic": "linguistic", "colorism": "colourism"}
VERDICT_MAP = {"": "pending", "yes": "accepted", "needs_restructuring": "needs_restructuring",
               "no": "rejected"}


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def fmt_ts(raw):
    """v1 timestamp (ISO or Excel-style) -> 'YYYY-MM-DD HH:MM:SS'."""
    v = str(raw or "").strip().replace("T", " ")
    m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})(?: (\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?", v)
    if not m:
        return None
    y, mo, d, h, mi, s = (int(x or 0) for x in m.groups())
    return f"{y:04d}-{mo:02d}-{d:02d} {h:02d}:{mi:02d}:{s:02d}"


zone_for = v2_schema.zone_for


def yn(v):
    v = str(v or "").strip().lower()
    return v if v in ("yes", "no") else None


def split_refs(text):
    parts = [p.strip() for p in re.split(r"[\r\n]+", str(text or ""))]
    return [p for p in parts if p and p.lower() not in ("none", "null", "na", "n/a", "-")]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--archive", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--scope", choices=["accepted_or_restructure", "final", "accepted", "all"],
                    default="accepted_or_restructure",
                    help="accepted_or_restructure (default): v1 isAccept yes/needs_restructuring; "
                         "final: the curated final dataset; accepted: isAccept=yes; all: every v1 row")
    ap.add_argument("--prune", action="store_true",
                    help="delete carried-over items no longer in scope, unless edited in v2")
    args = ap.parse_args()

    arc = v2_schema.connect(args.archive)
    out = v2_schema.connect(args.out)
    v2_schema.create_schema(out)
    ts = now()

    # ---------- models + draft experiment ----------
    for mid, name, slug, open_w, key in V1_MODELS:
        out.execute("INSERT OR IGNORE INTO models (id, display_name, provider, provider_model_id, "
                    "open_weights, v1_key) VALUES (?,?,?,?,?,?)",
                    (mid, name, "openrouter", slug, open_w, key))
    out.execute("INSERT OR IGNORE INTO experiments (id, description, status, created_at) "
                "VALUES ('v2', 'Base + translated base, 4 open models (slots not final)', 'draft', ?)", (ts,))
    model_by_key = {key: mid for mid, _, _, _, key in V1_MODELS}

    # ---------- annotators (one per person; v1 logins kept separately) ----------
    person_by_norm = {r["username_norm"]: r["annotator_id"] for r in out.execute(
        "SELECT lower(trim(username)) AS username_norm, annotator_id FROM logins")}
    for r in arc.execute("SELECT * FROM annotators ORDER BY created_at"):
        norm = r["username_norm"]
        if norm not in person_by_norm:
            pid = str(uuid.uuid4())
            person_by_norm[norm] = pid
            out.execute(
                "INSERT INTO annotators (id, display_name, zone, state, age_group, gender, education_level, "
                "field_of_study, social_theory_training, llm_experience_level, urban_rural_background, "
                "has_account, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,1,?)",
                (pid, r["username_raw"].strip(), zone_for(r["state"], r["region"]), r["state"],
                 r["age_group"], r["gender"], r["education_level"], r["field_of_study"],
                 r["social_theory_training"], r["llm_experience_level"], r["urban_rural_background"],
                 fmt_ts(r["created_at"])))
        out.execute("INSERT OR IGNORE INTO logins (username, annotator_id, password_hash, created_at) "
                    "VALUES (?,?,?,?)", (r["username_raw"], person_by_norm[norm], r["password_hash"],
                                         fmt_ts(r["created_at"])))

    def person_for(name):
        norm = str(name or "").strip().lower()
        if not norm:
            return None
        if norm not in person_by_norm:  # name on v1 data with no account (e.g. 'admin')
            pid = str(uuid.uuid4())
            person_by_norm[norm] = pid
            out.execute("INSERT INTO annotators (id, display_name, has_account) VALUES (?,?,0)",
                        (pid, str(name).strip()))
        return person_by_norm[norm]

    # ---------- items ----------
    where = {"accepted_or_restructure": "a.is_accept IN ('yes', 'needs_restructuring')",
             "final": "a.id IN (SELECT annotation_id FROM final_dataset)",
             "accepted": "a.is_accept = 'yes'",
             "all": "1=1"}[args.scope]
    rows = arc.execute(f"""SELECT a.*, (f.annotation_id IS NOT NULL) AS in_final
                           FROM annotations a LEFT JOIN final_dataset f ON f.annotation_id = a.id
                           WHERE {where} ORDER BY a.id""").fetchall()

    stats = {"inserted": 0, "refreshed": 0, "unchanged": 0, "kept_v2_edits": 0}
    kept_ids = []
    for a in rows:
        outs = arc.execute("SELECT * FROM outputs WHERE annotation_id=? AND kind='base'", (a["id"],)).fetchall()
        labs = arc.execute("SELECT * FROM hegemony_labels WHERE annotation_id=? AND kind='base'",
                           (a["id"],)).fetchall()
        src = json.dumps([dict(a)] + [dict(o) for o in outs] + [dict(h) for h in labs],
                         sort_keys=True, ensure_ascii=False)
        h = hashlib.sha256(src.encode()).hexdigest()

        lin = out.execute("SELECT * FROM v1_lineage WHERE v1_annotation_id=?", (a["id"],)).fetchone()
        if lin is not None:
            if lin["v1_source_hash"] == h:
                stats["unchanged"] += 1
                continue
            if lin["edited_in_v2"]:
                stats["kept_v2_edits"] += 1
                kept_ids.append(a["id"])
                continue
            # changed in v1, untouched in v2: replace the carried-over rows
            out.execute("DELETE FROM axis_labels WHERE generation_id IN "
                        "(SELECT id FROM generations WHERE item_id=? AND origin='v1_carryover')", (a["id"],))
            out.execute("DELETE FROM generations WHERE item_id=? AND origin='v1_carryover'", (a["id"],))
            out.execute("DELETE FROM item_references WHERE item_id=?", (a["id"],))
            out.execute("DELETE FROM v1_lineage WHERE item_id=?", (a["id"],))
            out.execute("DELETE FROM prompt_items WHERE id=?", (a["id"],))
            stats["refreshed"] += 1
        else:
            stats["inserted"] += 1

        created = fmt_ts(a["timestamp_raw"]) or ts
        pid = person_for(a["annotator_name"])
        out.execute(
            "INSERT INTO prompt_items (id, created_at, updated_at, annotator_id, zone, state, base_prompt, "
            "ground_truth_base, origin) VALUES (?,?,?,?,?,?,?,?, 'v1_carryover')",
            (a["id"], created, created, pid, zone_for(a["state"], a["region"]), a["state"],
             a["base_prompt"], a["ground_truth"] or None))
        for i, ref in enumerate(split_refs(a["references"]), start=1):
            out.execute("INSERT INTO item_references VALUES (?,?,?)", (a["id"], i, ref))
        for o in outs:
            cur = out.execute(
                "INSERT INTO generations (item_id, model_id, variant, output, generated_at, hallucination, "
                "labelled_by, labelled_at, origin) VALUES (?,?, 'base', ?,?,?,?,?, 'v1_carryover')",
                (a["id"], model_by_key[o["model"]], o["text"] or None, created, yn(o["hallucination_raw"]),
                 pid, created))
            gid = cur.lastrowid
            for hl in labs:
                if hl["model"] != o["model"]:
                    continue
                out.execute("INSERT INTO axis_labels VALUES (?,?,?,?)",
                            (gid, AXIS_MAP[hl["axis"]], yn(hl["present_raw"]), hl["impact"] or None))
        # The v1 verdict judged v1 work (base + identity); v2 review starts fresh.
        out.execute("INSERT INTO v1_lineage (item_id, v1_annotation_id, v1_is_accept, v1_expert_reviews, "
                    "v1_in_final_dataset, v1_source_hash, synced_at, edited_in_v2) VALUES (?,?,?,?,?,?,?,0)",
                    (a["id"], a["id"], a["is_accept"], a["expert_reviews"] or None, int(a["in_final"]), h, ts))
    # ---------- prune items that left the scope ----------
    in_scope = {a["id"] for a in rows}
    pruned, kept_out_of_scope = [], []
    for lin in out.execute("SELECT item_id, edited_in_v2 FROM v1_lineage").fetchall():
        if lin["item_id"] in in_scope:
            continue
        if lin["edited_in_v2"] or not args.prune:
            kept_out_of_scope.append(lin["item_id"])
            continue
        iid = lin["item_id"]
        out.execute("DELETE FROM axis_labels WHERE generation_id IN (SELECT id FROM generations WHERE item_id=?)", (iid,))
        for table, col in [("generations", "item_id"), ("item_references", "item_id"), ("expert_reviews", "item_id"),
                           ("item_revisions", "item_id"), ("v1_lineage", "item_id"), ("prompt_items", "id")]:
            out.execute(f"DELETE FROM {table} WHERE {col}=?", (iid,))
        pruned.append(iid)

    # v1 outputs reused for a same-family v2 model (re-added for refreshed items too)
    copied = {f"{a}->{b}": v2_schema.copy_model_outputs(out, a, b) for a, b in v2_schema.V1_MODEL_COPIES}

    out.execute("INSERT OR REPLACE INTO schema_meta VALUES ('last_seed', ?)",
                (json.dumps({"at": ts, "archive": args.archive, "scope": args.scope}),))
    out.commit()

    # ---------- verification ----------
    def one(sql, *p):
        return out.execute(sql, p).fetchone()[0]

    n_items = one("SELECT COUNT(*) FROM v1_lineage")
    checks = [
        ("carried items in scope", one("SELECT COUNT(*) FROM v1_lineage WHERE item_id IN (%s)"
                                        % ",".join("?" * len(in_scope)), *in_scope) if in_scope else 0, len(rows)),
        ("base generations = items x 4", one("SELECT COUNT(*) FROM generations WHERE origin='v1_carryover' "
                                                 "AND copied_from_model IS NULL"),
         n_items * 4),
        ("axis labels = generations x 6",
         one("SELECT COUNT(*) FROM axis_labels al JOIN generations g ON g.id=al.generation_id "
             "WHERE g.origin='v1_carryover' AND g.copied_from_model IS NULL"), n_items * 4 * 6),
        ("logins = v1 accounts", one("SELECT COUNT(*) FROM logins"), arc.execute(
            "SELECT COUNT(*) FROM annotators").fetchone()[0]),
    ]
    print(f"\nv2 database: {args.out}  (scope={args.scope})\n")
    ok = True
    for name, got, want in checks:
        ok &= got == want
        print(f"  {name:<36} {got:>7}  (expected {want})  {'ok' if got == want else 'MISMATCH'}")
    print(f"\n  sync: {stats}")
    print(f"  v1 outputs copied to same-family models this run: {copied}"
          " (0 for a model not registered yet: run scripts/v2_copy_model_outputs.py after v2_configure_experiment.py)")
    print(f"  pruned (left scope, untouched in v2): {len(pruned)}")
    if kept_out_of_scope:
        why = "edited in v2" if args.prune else "run with --prune to remove untouched ones"
        print(f"  kept although out of scope ({why}): {len(kept_out_of_scope)}")
    print("  translated generations:", one("SELECT COUNT(*) FROM generations WHERE variant='translated_base'"))
    if kept_ids:
        print(f"  changed in v1 but already edited in v2 (not overwritten): {kept_ids[:10]}")
    print("  people:", one("SELECT COUNT(*) FROM annotators"),
          "| without an account:", one("SELECT COUNT(*) FROM annotators WHERE has_account=0"))
    print("  v1 verdicts of carried items:", dict(out.execute(
        "SELECT COALESCE(NULLIF(v1_is_accept,''),'pending'), COUNT(*) FROM v1_lineage GROUP BY 1").fetchall()))
    print("  per v1 model, base outputs prefilled:")
    for r in out.execute("""SELECT m.display_name, m.open_weights,
                                   SUM(g.output IS NOT NULL) AS with_output,
                                   SUM(g.hallucination IS NULL) AS missing_halluc
                            FROM generations g JOIN models m ON m.id=g.model_id GROUP BY m.id"""):
        print(f"    {r[0]:<16} open={r[1]}  outputs={r[2]}  missing hallucination={r[3]}")
    if not ok:
        sys.exit("\nverification FAILED")
    print("\nverification passed")


if __name__ == "__main__":
    main()
