"""Admin queries, stats and exports for v2 items.

Mirrors the v1 admin page (filters, sort, summary counts, pagination,
dashboard stats, CSV export) but reads SQLite directly, so it is fast and
needs no "load" button.
"""
import csv
import io
import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

import v2_schema
from config import ONBOARDED_ANNOTATOR_USERNAMES
from v2_config import STATE_LANGUAGES, V2_EXPERIMENT_ID

ONBOARDED = {u.strip().lower() for u in ONBOARDED_ANNOTATOR_USERNAMES if u.strip()}

SORTS = {
    "updated_desc": "Recently updated",
    "updated_asc": "Least recently updated",
    "progress_desc": "Most complete first",
    "progress_asc": "Least complete first",
    "annotator_asc": "Created by (A–Z)",
    "state_asc": "State (A–Z)",
    "verdict": "Review status",
}
COMPLETION = {"complete": "Complete", "in_progress": "In progress", "not_started": "Not started"}
VERDICT_LABELS = {"pending": "Pending", "accepted": "Accepted",
                  "needs_restructuring": "Needs restructuring", "rejected": "Rejected"}
FILTER_KEYS = ["state", "creator", "assignee", "verdict", "completion", "submitted", "origin", "onboarded", "q",
               "sort"]


def all_rows(conn):
    """One dict per live item with progress, review and people fields."""
    n_slots = conn.execute("SELECT COUNT(*) FROM experiment_slots WHERE experiment_id=?",
                           (V2_EXPERIMENT_ID,)).fetchone()[0]
    rows = conn.execute(f"""
        WITH st AS (
            SELECT item_id,
                   SUM(variant='base' AND status='done') AS base_done,
                   SUM(variant='translated_base' AND status='done') AS trans_done
            FROM v_item_slot_status WHERE experiment_id='{V2_EXPERIMENT_ID}' GROUP BY item_id)
        SELECT p.id, p.state, p.origin, p.created_at, p.updated_at, p.base_prompt,
               p.translated_base_prompt, p.translated_language, p.ground_truth_translated_base,
               p.ground_truth_base, p.submitted_at, p.completed_at,
               p.annotator_id, p.assignee_id,
               a.display_name AS annotator_name, s.display_name AS assignee_name,
               COALESCE(r.verdict, 'pending') AS verdict, COALESCE(r.annotator_addressed, 0) AS addressed,
               r.reviewed_at, l.v1_is_accept,
               COALESCE(st.base_done, 0) AS base_done, COALESCE(st.trans_done, 0) AS trans_done,
               (SELECT COUNT(*) FROM generations g WHERE g.item_id=p.id AND g.origin='v2') AS v2_generations
        FROM prompt_items p
        LEFT JOIN annotators a ON a.id=p.annotator_id
        LEFT JOIN annotators s ON s.id=p.assignee_id
        LEFT JOIN expert_reviews r ON r.item_id=p.id
        LEFT JOIN v1_lineage l ON l.item_id=p.id
        LEFT JOIN st ON st.item_id=p.id
        WHERE p.deleted_at IS NULL""").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["n_slots"] = n_slots
        has_trans = bool((d["translated_base_prompt"] or "").strip())
        has_gt = bool((d["ground_truth_translated_base"] or "").strip())
        has_gt_base = bool((d["ground_truth_base"] or "").strip())
        # Same rule as v2_store.completion_problems, which gates Submit.
        if has_trans and has_gt and has_gt_base and d["base_done"] == n_slots and d["trans_done"] == n_slots:
            d["completion"] = "complete"
        elif has_trans or d["v2_generations"] or (d["origin"] == "v2"):
            d["completion"] = "in_progress"
        else:
            d["completion"] = "not_started"
        d["has_translation"] = has_trans
        d["has_gt_translated"] = has_gt
        d["submitted"] = bool(d["submitted_at"])
        # Submitted and waiting for the expert (a resubmission after restructuring counts too).
        d["awaiting_review"] = d["submitted"] and d["verdict"] in ("pending", "needs_restructuring")
        d["progress"] = (d["base_done"] + d["trans_done"]) / (2 * n_slots) if n_slots else 0
        d["onboarded"] = (d["annotator_name"] or "").strip().lower() in ONBOARDED
        out.append(d)
    return out


def apply_filters(rows, f):
    q = (f.get("q") or "").strip().lower()
    res = []
    for r in rows:
        if f.get("state") and r["state"] != f["state"]:
            continue
        if f.get("creator") and r["annotator_id"] != f["creator"]:
            continue
        if f.get("assignee") == "none":
            if r["assignee_id"]:
                continue
        elif f.get("assignee") and r["assignee_id"] != f["assignee"]:
            continue
        if f.get("verdict") and r["verdict"] != f["verdict"]:
            continue
        if f.get("completion") and r["completion"] != f["completion"]:
            continue
        if f.get("submitted") == "yes" and not r["submitted"]:
            continue
        if f.get("submitted") == "no" and r["submitted"]:
            continue
        if f.get("submitted") == "awaiting" and not r["awaiting_review"]:
            continue
        if f.get("origin") and r["origin"] != f["origin"]:
            continue
        if f.get("onboarded") == "only" and not r["onboarded"]:
            continue
        if q and q not in (r["base_prompt"] or "").lower() and q not in (r["translated_base_prompt"] or "").lower() \
                and q not in r["id"]:
            continue
        res.append(r)
    sort = f.get("sort") if f.get("sort") in SORTS else "updated_desc"
    verdict_order = {"needs_restructuring": 0, "pending": 1, "rejected": 2, "accepted": 3}
    keys = {
        "updated_desc": (lambda r: r["updated_at"] or "", True),
        "updated_asc": (lambda r: r["updated_at"] or "", False),
        "progress_desc": (lambda r: (r["progress"], r["updated_at"] or ""), True),
        "progress_asc": (lambda r: (r["progress"], r["updated_at"] or ""), False),
        "annotator_asc": (lambda r: ((r["annotator_name"] or "").casefold(), r["state"]), False),
        "state_asc": (lambda r: (r["state"], (r["annotator_name"] or "").casefold()), False),
        "verdict": (lambda r: (verdict_order.get(r["verdict"], 9), -(r["progress"])), False),
    }
    key, rev = keys[sort]
    res.sort(key=key, reverse=rev)
    return res


def summary(rows):
    c = Counter(r["verdict"] for r in rows)
    comp = Counter(r["completion"] for r in rows)
    return {"total": len(rows), **{v: c.get(v, 0) for v in VERDICT_LABELS},
            **{k: comp.get(k, 0) for k in COMPLETION},
            "awaiting_review": sum(1 for r in rows if r["awaiting_review"]),
            "submitted": sum(1 for r in rows if r["submitted"]),
            "addressed": sum(1 for r in rows if r["verdict"] == "needs_restructuring" and r["addressed"])}


def dashboard(conn, rows):
    """Totals, per-state progress and daily progress in annotations."""
    by_state = defaultdict(lambda: Counter())
    for r in rows:
        s = by_state[r["state"]]
        s["items"] += 1
        s[r["completion"]] += 1
        s["translated_prompt"] += r["has_translation"]
        s["submitted"] += r["submitted"]
        if r["verdict"] != "pending":
            s["reviewed"] += 1
        if r["verdict"] == "accepted":
            s["accepted"] += 1
    keys = ["items", "complete", "in_progress", "not_started", "translated_prompt", "submitted", "reviewed",
            "accepted"]
    states = sorted(({"state": k, **{key: v.get(key, 0) for key in keys}} for k, v in by_state.items()),
                    key=lambda x: (-x["items"], x["state"]))

    # Completed annotations = items with every part filled in (completion "complete"), whether or
    # not they were submitted. Day = completed_at, or the last save for items completed before
    # completed_at existed. Days are India time; timestamps are stored in UTC.
    done = [(r["state"], _ist_day(r["completed_at"] or r["updated_at"] or r["created_at"]))
            for r in rows if r["completion"] == "complete"]
    per_day = Counter(day for _, day in done)
    today = _ist_day(datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
    # One bar per day, from the first completion to today, including days with none.
    daily_progress = []
    if per_day:
        day = datetime.strptime(min(per_day), "%Y-%m-%d")
        last = datetime.strptime(max(today, max(per_day)), "%Y-%m-%d")
        while day <= last:
            key = day.strftime("%Y-%m-%d")
            daily_progress.append({"date": key, "completed": per_day.get(key, 0)})
            day += timedelta(days=1)

    week_start = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=6)).strftime("%Y-%m-%d")
    completed_by_state = defaultdict(Counter)
    for state, day in done:
        c = completed_by_state[state]
        c["total"] += 1
        c["today"] += day == today
        c["week"] += day >= week_start
    # Every state, including those with no items or completions yet.
    all_states = set(STATE_LANGUAGES) | set(completed_by_state) | set(by_state)
    completed_states = sorted(({"state": s, "items": by_state[s]["items"] if s in by_state else 0,
                                "today": completed_by_state[s]["today"], "week": completed_by_state[s]["week"],
                                "total": completed_by_state[s]["total"]} for s in all_states),
                              key=lambda x: (-x["total"], -x["items"], x["state"]))

    comp = Counter(r["completion"] for r in rows)
    totals = {
        "items": len(rows),
        "carried": sum(1 for r in rows if r["origin"] == "v1_carryover"),
        "new_v2": sum(1 for r in rows if r["origin"] == "v2"),
        "complete": comp.get("complete", 0),
        "in_progress": comp.get("in_progress", 0),
        "not_started": comp.get("not_started", 0),
        "submitted": sum(1 for r in rows if r["submitted"]),
        "awaiting_review": sum(1 for r in rows if r["awaiting_review"]),
        "states": sum(1 for v in by_state.values() if v["items"]),
    }
    return {"totals": totals, "states": states, "daily": daily_progress, "completed_states": completed_states,
            "completed_today": sum(c["today"] for c in completed_by_state.values()),
            "completed_week": sum(c["week"] for c in completed_by_state.values())}


def _ist_day(utc_text):
    """'YYYY-MM-DD' in India time for a 'YYYY-MM-DD HH:MM:SS' UTC timestamp."""
    t = datetime.strptime(utc_text[:19], "%Y-%m-%d %H:%M:%S") + timedelta(hours=5, minutes=30)
    return t.strftime("%Y-%m-%d")


def people_options(rows):
    creators, assignees = {}, {}
    for r in rows:
        if r["annotator_id"]:
            creators[r["annotator_id"]] = r["annotator_name"] or "—"
        if r["assignee_id"]:
            assignees[r["assignee_id"]] = r["assignee_name"] or "—"
    srt = lambda d: sorted(d.items(), key=lambda kv: (kv[1] or "").casefold())
    return srt(creators), srt(assignees)


# ---------------------------------------------------------------- exports

def export_jsonl(conn, ids):
    for item_id in ids:
        yield json.dumps(v2_schema.item_to_json(conn, item_id, V2_EXPERIMENT_ID), ensure_ascii=False) + "\n"


def _flatten(obj, prefix=""):
    out = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.update(_flatten(v, f"{prefix}{k}."))
    elif isinstance(obj, list):
        out[prefix.rstrip(".")] = "\n".join(str(x) for x in obj)
    else:
        out[prefix.rstrip(".")] = "" if obj is None else obj
    return out


def export_csv(conn, ids):
    """Flattened agreed-JSON columns, e.g. models.open_model_1.base.social.label."""
    rows = [_flatten(v2_schema.item_to_json(conn, i, V2_EXPERIMENT_ID)) for i in ids]
    header = list(rows[0].keys()) if rows else ["id"]
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=header, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow(r)
    return buf.getvalue()
