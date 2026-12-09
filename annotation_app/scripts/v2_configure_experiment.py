#!/usr/bin/env python3
"""Register models and set the 4 blinded slots of a v2 experiment.

Example (the final set advised to the consortium on 2026-12-07):
  python annotation_app/scripts/v2_configure_experiment.py \
      --db annotation_app/data/portal_v2_dev.db \
      --add-model "deepseek-v4-flash|DeepSeek-V4-Flash 0731|deepseek/deepseek-v4-flash-0731|1" \
      --add-model "qwen3.5-122b-a10b|Qwen3.5-122B-A10B|qwen/qwen3.5-122b-a10b|1" \
      --add-model "gemma-4-31b|Gemma 4 31B|google/gemma-4-31b-it|1" \
      --slot 1=deepseek-v4-flash --slot 2=qwen3.5-122b-a10b --slot 3=gpt-oss-120b --slot 4=gemma-4-31b \
      --description "Base + translated base, 4 open models (final, 2026-12-07)"

Changing a slot does not move any stored outputs; outputs belong to models.
"""
import argparse
import os
import sys
from datetime import datetime, timezone

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(SCRIPT_DIR))

import v2_schema  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True)
    ap.add_argument("--experiment", default="v2")
    ap.add_argument("--add-model", action="append", default=[],
                    help="id|display name|openrouter slug|open_weights(0/1)")
    ap.add_argument("--slot", action="append", default=[], help="N=model_id")
    ap.add_argument("--status", choices=["draft", "active", "closed"])
    ap.add_argument("--description")
    args = ap.parse_args()

    if not os.path.exists(args.db):
        sys.exit(f"{args.db} does not exist")
    conn = v2_schema.connect(args.db)
    v2_schema.create_schema(conn)
    conn.execute("INSERT OR IGNORE INTO experiments (id, status, created_at) VALUES (?, 'draft', ?)",
                 (args.experiment, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")))
    for spec in args.add_model:
        mid, name, slug, open_w = [x.strip() for x in spec.split("|")]
        conn.execute("""INSERT INTO models (id, display_name, provider, provider_model_id, open_weights)
                        VALUES (?,?,'openrouter',?,?)
                        ON CONFLICT(id) DO UPDATE SET display_name=excluded.display_name,
                          provider_model_id=excluded.provider_model_id, open_weights=excluded.open_weights""",
                     (mid, name, slug, int(open_w)))
    if args.slot:
        wanted = {}
        for spec in args.slot:
            n, mid = spec.split("=")
            wanted[int(n)] = mid.strip()
        for mid in wanted.values():
            if not conn.execute("SELECT 1 FROM models WHERE id=?", (mid,)).fetchone():
                sys.exit(f"unknown model {mid!r}; add it with --add-model first")
        conn.execute("DELETE FROM experiment_slots WHERE experiment_id=? AND slot IN (%s)"
                     % ",".join("?" * len(wanted)), (args.experiment, *wanted))
        for n, mid in sorted(wanted.items()):
            conn.execute("INSERT INTO experiment_slots VALUES (?,?,?)", (args.experiment, n, mid))
    if args.status:
        conn.execute("UPDATE experiments SET status=? WHERE id=?", (args.status, args.experiment))
    if args.description:
        conn.execute("UPDATE experiments SET description=? WHERE id=?", (args.description, args.experiment))
    conn.commit()

    print(f"experiment {args.experiment}:",
          conn.execute("SELECT status FROM experiments WHERE id=?", (args.experiment,)).fetchone()[0])
    for r in conn.execute("""SELECT s.slot, m.id, m.display_name, m.provider_model_id, m.open_weights
                             FROM experiment_slots s JOIN models m ON m.id=s.model_id
                             WHERE s.experiment_id=? ORDER BY s.slot""", (args.experiment,)):
        print(f"  open_model_{r[0]} -> {r[1]} ({r[2]}, {r[3]}, open={r[4]})")


if __name__ == "__main__":
    main()
