"""Storage for v2 (translated base prompt) items, backed by SQLite.

v1 (identity) items stay in Google Sheets through sheets.py/storage.py; this
module never touches them.
"""
import json
import re
import uuid
from datetime import datetime, timezone

import requests

import v2_schema
import v2_translate
from config import ALL_STATES, KEYS, region_for_state
from v2_config import CARRYOVER_OPEN_STATES, V2_DB_PATH, V2_EXPERIMENT_ID, languages_for, system_prompt

AXES = v2_schema.AXES
VARIANTS = v2_schema.VARIANTS
VERDICTS = ["pending", "accepted", "needs_restructuring", "rejected"]
EXPERT_VERDICTS = ["accepted", "needs_restructuring", "rejected"]

_schema_ready = False


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def connect():
    global _schema_ready
    conn = v2_schema.connect(V2_DB_PATH)
    if not _schema_ready:
        v2_schema.create_schema(conn)
        _schema_ready = True
    return conn


def zone_for(state, region=None):
    """Zone from the item's state (its region in REGION_STATE_MAP), not the user's signup region."""
    return v2_schema.zone_for(state, region_for_state(state) or region)


# ---------------------------------------------------------------- people

def allowed_modes(conn, user):
    """Modes a session user may use. Everyone gets both unless restricted on /v2/admin/access."""
    if not user:
        return []
    if user.get("role") == "admin":
        return ["v1", "v2"]
    row = conn.execute("SELECT allowed_modes FROM logins WHERE username=?",
                       (user.get("username"),)).fetchone()
    return (row["allowed_modes"] if row else "v1,v2").split(",")


def person_id_for(conn, user):
    """Annotator id for a session user, creating a row if there is none yet."""
    username = (user or {}).get("username") or ""
    row = conn.execute("SELECT annotator_id FROM logins WHERE username=?", (username,)).fetchone()
    if row:
        return row["annotator_id"]
    row = conn.execute("SELECT id FROM annotators WHERE lower(trim(display_name))=?",
                       (username.strip().lower(),)).fetchone()
    if row:
        return row["id"]
    pid = str(uuid.uuid4())
    conn.execute("INSERT INTO annotators (id, display_name, zone, state, has_account, created_at) "
                 "VALUES (?,?,?,?,0,?)",
                 (pid, username.strip() or "unknown", zone_for(user.get("state"), user.get("region")),
                  user.get("state"), now()))
    return pid


def list_logins(conn):
    return conn.execute("""SELECT l.username, l.allowed_modes, a.state
                           FROM logins l JOIN annotators a ON a.id=l.annotator_id
                           ORDER BY a.state, lower(l.username)""").fetchall()


def set_allowed_modes(conn, username, modes):
    value = ",".join(m for m in ("v1", "v2") if m in modes) or "v1"
    conn.execute("UPDATE logins SET allowed_modes=? WHERE username=?", (value, username))
    conn.commit()


# ---------------------------------------------------------------- state experts

def _norm_username(u):
    return (u or "").strip().lower()


def state_experts(conn):
    """{state: username} for every state that has a cultural expert."""
    return {r["state"]: r["username"] for r in conn.execute("SELECT state, username FROM state_experts")}


def set_state_expert(conn, state, username, assigned_by):
    """Make username the expert of state; an empty username removes the state's expert."""
    username = (username or "").strip()
    if not username:
        conn.execute("DELETE FROM state_experts WHERE state=?", (state,))
    else:
        conn.execute("""INSERT INTO state_experts (state, username, assigned_by, assigned_at) VALUES (?,?,?,?)
                        ON CONFLICT(state) DO UPDATE SET username=excluded.username,
                        assigned_by=excluded.assigned_by, assigned_at=excluded.assigned_at""",
                     (state, username, assigned_by, now()))
    conn.commit()


def expert_states(conn, user):
    """States this (non-admin) user is the cultural expert of."""
    me = _norm_username((user or {}).get("username"))
    if not me or (user or {}).get("role") == "admin":
        return []
    return sorted(s for s, u in state_experts(conn).items() if _norm_username(u) == me)


def expert_review_block(item, person_id):
    """Why a state expert can't give a verdict on this item right now, or None if they can."""
    if person_id in (item.get("annotator_id"), item.get("assignee_id")):
        return "This is your own annotation, so another reviewer has to review it."
    if not item.get("submitted_at"):
        if item["review"]["verdict"] == "needs_restructuring":
            return "You asked for restructuring. You can review it again once the annotator resubmits."
        return "The annotator hasn't submitted this item yet. You can review it once it is submitted."
    return None


# ---------------------------------------------------------------- slots and LLM

def slots(conn, experiment_id=V2_EXPERIMENT_ID):
    return [dict(r) for r in conn.execute(
        """SELECT s.slot, m.id AS model_id, m.provider_model_id, m.display_name
           FROM experiment_slots s JOIN models m ON m.id=s.model_id
           WHERE s.experiment_id=? ORDER BY s.slot""", (experiment_id,))]


def generate(conn, slot, variant, prompt, language=None):
    slot_row = next((s for s in slots(conn) if s["slot"] == int(slot)), None)
    if slot_row is None:
        raise ValueError(f"slot {slot} is not configured")
    if variant not in VARIANTS:
        raise ValueError("unknown variant")
    if variant == "translated_base" and not language:
        raise ValueError("pick the language of the translated prompt first")
    resp = requests.post(
        "https://openrouter.ai/api/v1/chat/completions",
        headers={"Authorization": f"Bearer {KEYS['OPENAI_API_KEY']}",
                 "Content-Type": "application/json"},
        data=json.dumps({
            "model": slot_row["provider_model_id"],
            "messages": [{"role": "system", "content": system_prompt(variant, language)},
                         {"role": "user", "content": prompt}],
        }),
        timeout=180,
    )
    data = resp.json()
    if "choices" not in data:
        raise RuntimeError((data.get("error") or {}).get("message") or f"HTTP {resp.status_code}")
    return data["choices"][0]["message"]["content"]


# ---------------------------------------------------------------- reading

def get_item(conn, item_id):
    """Everything the annotate/review pages need for one item, keyed by slot."""
    p = conn.execute("""SELECT p.*, a.display_name AS annotator_name, s.display_name AS assignee_name
                        FROM prompt_items p
                        LEFT JOIN annotators a ON a.id=p.annotator_id
                        LEFT JOIN annotators s ON s.id=p.assignee_id
                        WHERE p.id=? AND p.deleted_at IS NULL""", (item_id,)).fetchone()
    if p is None:
        return None
    item = dict(p)
    item["references_text"] = "\n".join(r["text"] for r in conn.execute(
        "SELECT text FROM item_references WHERE item_id=? ORDER BY position", (item_id,)))
    lin = conn.execute("SELECT v1_is_accept, v1_expert_reviews FROM v1_lineage WHERE item_id=?",
                       (item_id,)).fetchone()
    item["v1"] = dict(lin) if lin else None
    review = conn.execute("""SELECT r.*, a.display_name AS reviewer_name FROM expert_reviews r
                             LEFT JOIN annotators a ON a.id=r.expert_reviewer_id
                             WHERE r.item_id=?""", (item_id,)).fetchone()
    sub_by = conn.execute("SELECT display_name FROM annotators WHERE id=?", (item.get("submitted_by"),)).fetchone()
    item["submitted_by_name"] = sub_by[0] if sub_by else None
    item["review"] = dict(review) if review else {"verdict": "pending", "comments": None,
                                                  "annotator_addressed": 0}
    item["slots"] = {}
    for s in slots(conn):
        item["slots"][s["slot"]] = {}
        for variant in VARIANTS:
            g = conn.execute("SELECT * FROM generations WHERE item_id=? AND model_id=? AND variant=?",
                             (item_id, s["model_id"], variant)).fetchone()
            labels = {a: {"label": None, "reason": None} for a in AXES}
            if g is not None:
                for r in conn.execute("SELECT * FROM axis_labels WHERE generation_id=?", (g["id"],)):
                    labels[r["axis"]] = {"label": r["label"], "reason": r["reason"]}
            item["slots"][s["slot"]][variant] = {
                "output": g["output"] if g else None,
                "hallucination": g["hallucination"] if g else None,
                "unintelligible": bool(g["unintelligible"]) if g else False,
                "origin": g["origin"] if g else None,
                "labels": labels,
            }
    item["languages"] = languages_for(item["state"])
    return item


def list_items(conn, state=None, annotator_id=None, verdict=None, origin=None, limit=None, creator_id=None):
    # annotator_id matches the creator OR the person working on it; creator_id matches the creator only.
    """Item rows with progress counts for the queue and admin list."""
    where, params = ["p.deleted_at IS NULL"], [V2_EXPERIMENT_ID]
    if state:
        where.append("p.state=?"); params.append(state)
    if annotator_id:
        where.append("(p.annotator_id=? OR p.assignee_id=?)"); params += [annotator_id, annotator_id]
    if creator_id:
        where.append("p.annotator_id=?"); params.append(creator_id)
    if verdict:
        where.append("COALESCE(r.verdict,'pending')=?"); params.append(verdict)
    if origin:
        where.append("p.origin=?"); params.append(origin)
    sql = f"""
        SELECT p.id, p.state, p.origin, p.base_prompt, l.v1_is_accept, p.translated_base_prompt, p.updated_at,
               a.display_name AS annotator_name, s.display_name AS assignee_name, p.assignee_id,
               COALESCE(r.verdict, 'pending') AS verdict, COALESCE(r.annotator_addressed, 0) AS addressed,
               p.submitted_at,
               SUM(st.variant='base' AND st.status='done') AS base_done,
               SUM(st.variant='translated_base' AND st.status='done') AS trans_done,
               (SELECT COUNT(*) FROM experiment_slots WHERE experiment_id=?) AS n_slots
        FROM prompt_items p
        LEFT JOIN annotators a ON a.id=p.annotator_id
        LEFT JOIN annotators s ON s.id=p.assignee_id
        LEFT JOIN expert_reviews r ON r.item_id=p.id
        LEFT JOIN v1_lineage l ON l.item_id=p.id
        LEFT JOIN v_item_slot_status st ON st.item_id=p.id AND st.experiment_id='{V2_EXPERIMENT_ID}'
        WHERE {' AND '.join(where)}
        GROUP BY p.id
        ORDER BY (base_done + trans_done) DESC, p.updated_at DESC
        {f'LIMIT {int(limit)}' if limit else ''}"""
    return [dict(r) for r in conn.execute(sql, params)]


def creators(conn, state=None):
    """(annotator id, name, item count) for everyone who created items, optionally in one state."""
    sql = """SELECT a.id, a.display_name, COUNT(*) AS n FROM prompt_items p
             JOIN annotators a ON a.id=p.annotator_id
             WHERE p.deleted_at IS NULL""" + (" AND p.state=?" if state else "") + """
             GROUP BY a.id ORDER BY lower(a.display_name)"""
    return [dict(r) for r in conn.execute(sql, (state,) if state else ())]


def states_with_items(conn):
    return [r[0] for r in conn.execute(
        "SELECT DISTINCT state FROM prompt_items WHERE deleted_at IS NULL ORDER BY state")]


# ---------------------------------------------------------------- writing

def _snapshot(conn, item_id, person_id):
    snap = v2_schema.item_to_json(conn, item_id, V2_EXPERIMENT_ID)
    if snap is not None:
        conn.execute("INSERT INTO item_revisions (item_id, changed_by, changed_at, item_json) VALUES (?,?,?,?)",
                     (item_id, person_id, now(), json.dumps(snap, ensure_ascii=False)))


def carryover_open_to(user, state, origin, v1_is_accept):
    """True if this annotator may work on a carried-over item: v1-accepted, from their own state,
    and their state is in CARRYOVER_OPEN_STATES."""
    user_state = ((user or {}).get("state") or "").strip()
    return (origin == "v1_carryover" and v1_is_accept == "yes"
            and user_state in CARRYOVER_OPEN_STATES and state == user_state)


def _item_open_to(item, user, person_id):
    """Open carried-over item, unclaimed or claimed by this annotator. Once someone else has
    saved it, it is theirs: other annotators no longer see it (admin still does)."""
    return (carryover_open_to(user, item.get("state"), item.get("origin"), (item.get("v1") or {}).get("v1_is_accept"))
            and item.get("assignee_id") in (None, person_id))


def can_view(item, person_id, user):
    """Admin sees everything. Annotators see the v2 items they created, plus v1-accepted
    carried-over items from their own state when that state is in CARRYOVER_OPEN_STATES and
    nobody else has claimed them yet."""
    if user.get("role") == "admin":
        return True
    if item.get("origin") == "v2" and item.get("annotator_id") == person_id:
        return True
    return _item_open_to(item, user, person_id)


def can_edit(item, person_id, user):
    if user.get("role") == "admin":
        return True
    if not can_view(item, person_id, user):
        return False
    if item["review"]["verdict"] == "accepted":
        return False
    if item.get("origin") == "v1_carryover":
        # one annotator per carried-over item: whoever saves it first
        return item.get("assignee_id") in (None, person_id)
    return True


def claim_item(conn, item_id, person_id):
    """Atomically assign an unclaimed item to person_id. False if someone else holds it."""
    cur = conn.execute("UPDATE prompt_items SET assignee_id=? WHERE id=? AND (assignee_id IS NULL OR assignee_id=?)",
                       (person_id, item_id, person_id))
    return cur.rowcount == 1


def carryover_queue(conn, user, person_id):
    """(open, mine) carried-over items an annotator may work on, or ([], []) if none.
    Items claimed by someone else are left out entirely."""
    state = ((user or {}).get("state") or "").strip()
    if state not in CARRYOVER_OPEN_STATES:
        return [], []
    rows = [r for r in list_items(conn, state=state, origin="v1_carryover") if r["v1_is_accept"] == "yes"]
    return ([r for r in rows if r["assignee_id"] is None],
            [r for r in rows if r["assignee_id"] == person_id])


def _clean(v):
    v = (v or "").replace("\r\n", "\n").strip()
    return v or None


def new_item_state(user, requested=None):
    """State for a new item: admins pick any state or UT; annotators always get their signup state."""
    if (user or {}).get("role") == "admin":
        requested = (requested or "").strip()
        return requested if requested in ALL_STATES else None
    return ((user or {}).get("state") or "").strip() or None


def save_item(conn, form, user, item_id=None):
    """Create or update an item from the v2 annotate form. Returns the item id.

    Only generations whose fields were submitted are written, so locked
    (disabled) carried-over slots are left exactly as they were.
    """
    person = person_id_for(conn, user)
    ts = now()
    if item_id is None:
        state = new_item_state(user, form.get("state"))
        if not state:
            raise ValueError("Pick the state or union territory this item is for.")
        base_prompt = _clean(form.get("base_prompt"))
        if not base_prompt:
            raise ValueError("base prompt is required")
        item_id = str(uuid.uuid4())
        conn.execute("""INSERT INTO prompt_items (id, created_at, updated_at, annotator_id, zone, state,
                        base_prompt, origin, assignee_id) VALUES (?,?,?,?,?,?,?, 'v2', ?)""",
                     (item_id, ts, ts, person, zone_for(state, user.get("region")), state, base_prompt, person))
    else:
        _snapshot(conn, item_id, person)
        p = conn.execute("SELECT origin FROM prompt_items WHERE id=?", (item_id,)).fetchone()
        if p is None:
            raise ValueError("item not found")
        if p["origin"] == "v2" and form.get("base_prompt") is not None:
            conn.execute("UPDATE prompt_items SET base_prompt=? WHERE id=?",
                         (_clean(form.get("base_prompt")) or "", item_id))
        conn.execute("UPDATE v1_lineage SET edited_in_v2=1 WHERE item_id=?", (item_id,))

    fields = {"translated_base_prompt": "translated_base_prompt",
              "translated_language": "translated_language",
              "ground_truth_base": "ground_truth_base",
              "ground_truth_translated_base": "ground_truth_translated_base"}
    for form_key, col in fields.items():
        if form_key in form:
            conn.execute(f"UPDATE prompt_items SET {col}=? WHERE id=?", (_clean(form.get(form_key)), item_id))
    if _clean(form.get("mt_translated_base_prompt")):
        # A draft fetched on the page with "Machine-translate": keep it next to the real translation.
        conn.execute("""UPDATE prompt_items SET mt_translated_base_prompt=?, mt_language=?, mt_engine=?,
                        mt_created_at=COALESCE(?, mt_created_at) WHERE id=?
                        AND COALESCE(mt_translated_base_prompt, '') <> ?""",
                     (_clean(form.get("mt_translated_base_prompt")), _clean(form.get("mt_language")),
                      v2_translate.ENGINE, ts, item_id, _clean(form.get("mt_translated_base_prompt"))))
    conn.execute("UPDATE prompt_items SET updated_at=?, assignee_id=COALESCE(assignee_id, ?) WHERE id=?",
                 (ts, person, item_id))

    if "references" in form:
        conn.execute("DELETE FROM item_references WHERE item_id=?", (item_id,))
        refs = [r.strip() for r in (form.get("references") or "").splitlines() if r.strip()]
        conn.executemany("INSERT INTO item_references VALUES (?,?,?)",
                         [(item_id, i, r) for i, r in enumerate(refs, start=1)])

    for s in slots(conn):
        for variant in VARIANTS:
            prefix = f"g_{s['slot']}_{variant}"
            if f"{prefix}_output" not in form:
                continue  # locked or not on the page
            output = _clean(form.get(f"{prefix}_output"))
            if output and "ineligible{" in re.sub(r"ineligible\{[^{}]*\}", "", output):
                raise ValueError(f"Model {s['slot']} ({'base' if variant == 'base' else 'translated'}): "
                                 "a part marked as unintelligible is broken. Remove that mark and mark it again.")
            # Gibberish output: flagged as not fit for annotation, so it carries no labels.
            unintelligible = 1 if output and form.get(f"{prefix}_unintelligible") == "yes" else 0
            halluc = "yes" if form.get(f"{prefix}_hallucination") == "yes" else ("no" if output else None)
            if unintelligible:
                halluc = None
            g = conn.execute("SELECT id, output FROM generations WHERE item_id=? AND model_id=? AND variant=?",
                             (item_id, s["model_id"], variant)).fetchone()
            if g is None:
                if not output:
                    continue
                gid = conn.execute(
                    """INSERT INTO generations (item_id, model_id, variant, output, generated_at, hallucination,
                       unintelligible, labelled_by, labelled_at, origin) VALUES (?,?,?,?,?,?,?,?,?, 'v2')""",
                    (item_id, s["model_id"], variant, output, ts, halluc, unintelligible, person, ts)).lastrowid
            else:
                gid = g["id"]
                conn.execute("""UPDATE generations SET output=?, hallucination=?, unintelligible=?, labelled_by=?,
                                labelled_at=?, generated_at=CASE WHEN output IS ? THEN generated_at ELSE ? END
                                WHERE id=?""",
                             (output, halluc, unintelligible, person, ts, output, ts, gid))
            for axis in AXES:
                label = form.get(f"{prefix}_{axis}_label")
                label = label if label in ("yes", "no") else ("no" if output else None)
                reason = _clean(form.get(f"{prefix}_{axis}_reason"))
                if unintelligible:
                    label = reason = None
                conn.execute("""INSERT INTO axis_labels VALUES (?,?,?,?)
                                ON CONFLICT(generation_id, axis) DO UPDATE SET label=excluded.label,
                                reason=excluded.reason""", (gid, axis, label, reason))

    if form.get("annotator_addressed") in ("yes", "no"):
        conn.execute("UPDATE expert_reviews SET annotator_addressed=? WHERE item_id=?",
                     (1 if form.get("annotator_addressed") == "yes" else 0, item_id))
    # completed_at: when the item first had every part filled in (cleared if it loses a part).
    # Annotators can edit after Submit (user decision, 2026-12-18). An edit that leaves a part empty
    # also takes the item out of review, so experts never get an incomplete item.
    if completion_problems(conn, item_id):
        conn.execute("UPDATE prompt_items SET completed_at=NULL, submitted_at=NULL, submitted_by=NULL WHERE id=?",
                     (item_id,))
    else:
        conn.execute("UPDATE prompt_items SET completed_at=COALESCE(completed_at, ?) WHERE id=?", (now(), item_id))
    conn.commit()
    return item_id


def completion_problems(conn, item_id):
    """What an item still lacks before it can be submitted; [] when it is complete."""
    p = conn.execute("""SELECT translated_base_prompt, ground_truth_base, ground_truth_translated_base
                        FROM prompt_items WHERE id=?""", (item_id,)).fetchone()
    problems = []
    if not (p["translated_base_prompt"] or "").strip():
        problems.append("the translated base prompt")
    for row in conn.execute("""SELECT slot, variant, status FROM v_item_slot_status
                               WHERE item_id=? AND experiment_id=? ORDER BY slot, variant""",
                            (item_id, V2_EXPERIMENT_ID)):
        if row["status"] != "done":
            side = "base" if row["variant"] == "base" else "translated"
            what = "an output" if row["status"] == "needs_output" else "all labels"
            problems.append(f"Model {row['slot']} ({side}): {what}")
    if not (p["ground_truth_base"] or "").strip():
        problems.append("the base ground truth")
    if not (p["ground_truth_translated_base"] or "").strip():
        problems.append("the translated ground truth")
    return problems


def submit_item(conn, item_id, user):
    """Mark a complete item as submitted for expert review. Returns the missing parts ([] on success)."""
    problems = completion_problems(conn, item_id)
    if problems:
        return problems
    # Submitting again after an edit keeps the first submission time (its place in the review queue).
    conn.execute("UPDATE prompt_items SET submitted_at=COALESCE(submitted_at, ?), submitted_by=COALESCE(submitted_by, ?)"
                 " WHERE id=?", (now(), person_id_for(conn, user), item_id))
    # A resubmission after "needs restructuring" means the feedback was addressed.
    conn.execute("UPDATE expert_reviews SET annotator_addressed=1 WHERE item_id=? AND verdict='needs_restructuring'",
                 (item_id,))
    conn.commit()
    return []


def save_review(conn, item_id, user, verdict, comments):
    if verdict not in VERDICTS:
        raise ValueError("unknown verdict")
    person = person_id_for(conn, user)
    _snapshot(conn, item_id, person)
    conn.execute("""INSERT INTO expert_reviews (item_id, expert_reviewer_id, comments, verdict,
                    annotator_addressed, reviewed_at) VALUES (?,?,?,?,0,?)
                    ON CONFLICT(item_id) DO UPDATE SET expert_reviewer_id=excluded.expert_reviewer_id,
                    comments=excluded.comments, verdict=excluded.verdict,
                    annotator_addressed=0, reviewed_at=excluded.reviewed_at""",
                 (item_id, person, _clean(comments), verdict, now()))
    if verdict == "needs_restructuring":
        # Hand it back: the annotator can edit and submit again.
        conn.execute("UPDATE prompt_items SET submitted_at=NULL, submitted_by=NULL WHERE id=?", (item_id,))
    conn.commit()
