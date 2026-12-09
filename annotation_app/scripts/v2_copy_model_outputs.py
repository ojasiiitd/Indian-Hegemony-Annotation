"""Copy carried-over v1 base outputs and labels to a same-family v2 model.

By default it applies v2_schema.V1_MODEL_COPIES (DeepSeek V3.2 -> DeepSeek-V4-Flash).
Only items without a base output for the target model get a copy, so v2 work is
never overwritten; copies stay locked as "from v1" and record copied_from_model.
seed_v2_from_archive.py runs the same copy at the end of every seed. Repeatable.

  python annotation_app/scripts/v2_copy_model_outputs.py --db annotation_app/data/portal_v2.db
  python annotation_app/scripts/v2_copy_model_outputs.py --db … --from deepseek-v3.2 --to deepseek-v4-flash
"""
import argparse
import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(SCRIPT_DIR))

import v2_schema  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True)
    ap.add_argument("--from", dest="src", help="source model id (default: V1_MODEL_COPIES)")
    ap.add_argument("--to", dest="dst", help="target model id")
    args = ap.parse_args()
    if not os.path.exists(args.db):
        sys.exit(f"no such database: {args.db}")
    if bool(args.src) != bool(args.dst):
        sys.exit("give both --from and --to, or neither")
    pairs = [(args.src, args.dst)] if args.src else v2_schema.V1_MODEL_COPIES

    conn = v2_schema.connect(args.db)
    v2_schema.create_schema(conn)  # adds generations.copied_from_model to older DBs
    known = {r[0] for r in conn.execute("SELECT id FROM models")}
    for src, dst in pairs:
        for m in (src, dst):
            if m not in known:
                sys.exit(f"model {m!r} is not registered in {args.db}")
        n = v2_schema.copy_model_outputs(conn, src, dst)
        conn.commit()
        one = lambda sql, *p: conn.execute(sql, p).fetchone()[0]  # noqa: E731
        src_n = one("SELECT COUNT(*) FROM generations WHERE model_id=? AND variant='base' AND origin='v1_carryover'", src)
        copies = one("SELECT COUNT(*) FROM generations WHERE model_id=? AND copied_from_model=?", dst, src)
        missing = one("""SELECT COUNT(*) FROM generations g WHERE g.model_id=? AND g.variant='base'
                         AND g.origin='v1_carryover' AND NOT EXISTS (SELECT 1 FROM generations d
                         WHERE d.item_id=g.item_id AND d.model_id=? AND d.variant='base')""", src, dst)
        lab_src = one("""SELECT COUNT(*) FROM axis_labels a JOIN generations g ON g.id=a.generation_id
                         WHERE g.model_id=? AND g.variant='base' AND g.origin='v1_carryover'""", src)
        lab_dst = one("""SELECT COUNT(*) FROM axis_labels a JOIN generations g ON g.id=a.generation_id
                         WHERE g.model_id=? AND g.copied_from_model=?""", dst, src)
        print(f"{src} -> {dst}: copied now {n}; copies in total {copies} of {src_n} source outputs; "
              f"source items still without a {dst} base output: {missing}")
        print(f"  axis labels: source {lab_src}, copies {lab_dst}")


if __name__ == "__main__":
    main()
