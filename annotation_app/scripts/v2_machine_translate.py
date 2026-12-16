"""Pre-fill machine-translation drafts of v2 base prompts (Gemini 3.8 Flash via OpenRouter,
see v2_translate.py; Google Translate until 2026-12-16).

Each draft goes in prompt_items.mt_* and is shown to the annotator as an
unverified starting point; the real translated_base_prompt is never written.
The target language is the item's translated_language, else the state's default.

Repeatable: skips items that already have a human translation or a draft in
the same language (use --force to redo drafts). Run from the repo root:

  python annotation_app/scripts/v2_machine_translate.py --db annotation_app/data/portal_v2_dev.db
  python annotation_app/scripts/v2_machine_translate.py --db annotation_app/data/portal_v2.db --state Maharashtra --limit 20
"""
import argparse
import os
import sys
import time
from collections import Counter
from datetime import datetime, timezone

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(SCRIPT_DIR))

import v2_schema  # noqa: E402
import v2_translate  # noqa: E402
from v2_config import languages_for  # noqa: E402


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True)
    ap.add_argument("--state", help="only this state")
    ap.add_argument("--limit", type=int, help="translate at most N items")
    ap.add_argument("--sleep", type=float, default=0.4, help="seconds between requests (default 0.4)")
    ap.add_argument("--force", action="store_true", help="redo existing drafts")
    ap.add_argument("--dry-run", action="store_true", help="count only, translate nothing")
    args = ap.parse_args()

    if not os.path.exists(args.db):
        sys.exit(f"no such database: {args.db}")
    conn = v2_schema.connect(args.db)
    v2_schema.create_schema(conn)  # adds the mt_* columns to older DBs

    sql = """SELECT id, state, base_prompt, translated_language, mt_language, mt_translated_base_prompt
             FROM prompt_items
             WHERE deleted_at IS NULL AND COALESCE(TRIM(translated_base_prompt), '') = ''"""
    params = []
    if args.state:
        sql += " AND state=?"
        params.append(args.state)
    rows = conn.execute(sql + " ORDER BY state, created_at", params).fetchall()

    stats = Counter()
    todo = []
    for r in rows:
        language = r["translated_language"] or (languages_for(r["state"]) or [None])[0]
        if not v2_translate.supported(language):
            stats[f"skipped: no machine translation ({language or 'none'})"] += 1
            continue
        if r["mt_translated_base_prompt"] and r["mt_language"] == language and not args.force:
            stats["skipped: draft already there"] += 1
            continue
        todo.append((r, language))
    if args.limit:
        todo = todo[:args.limit]

    print(f"items without a human translation: {len(rows)}; to translate now: {len(todo)}")
    if args.dry_run:
        for k, v in sorted(stats.items()):
            print(f"  {k}: {v}")
        print("  by language:", dict(Counter(lang for _, lang in todo)))
        return

    failures = []
    for i, (r, language) in enumerate(todo, start=1):
        for attempt in range(3):
            try:
                text = v2_translate.machine_translate(r["base_prompt"], language)
                break
            except Exception as e:  # network hiccup or rate limit: back off and retry
                err = e
                time.sleep(2 * (attempt + 1))
        else:
            failures.append((r["id"], str(err)))
            stats["failed"] += 1
            continue
        conn.execute("""UPDATE prompt_items SET mt_translated_base_prompt=?, mt_language=?, mt_engine=?,
                        mt_created_at=? WHERE id=?""", (text, language, v2_translate.ENGINE, now(), r["id"]))
        stats[f"translated: {language}"] += 1
        if i % 25 == 0:
            conn.commit()
            print(f"  {i}/{len(todo)}", flush=True)
        time.sleep(args.sleep)
    conn.commit()

    for k, v in sorted(stats.items()):
        print(f"  {k}: {v}")
    for item_id, err in failures[:10]:
        print(f"  FAILED {item_id}: {err}")
    total = conn.execute("SELECT COUNT(*) FROM prompt_items WHERE deleted_at IS NULL "
                         "AND mt_translated_base_prompt IS NOT NULL").fetchone()[0]
    print(f"items with a machine-translation draft now: {total}")


if __name__ == "__main__":
    main()
