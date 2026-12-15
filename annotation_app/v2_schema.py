"""Schema for the v2 annotation site (base prompt + translated base prompt).

NOT wired into the website yet. The current site (base + identity prompts)
keeps running on Google Sheets until the v2 routes are built.

Design:
- A prompt item is one base prompt with its translation, ground truths and
  references. Items carried over from v1 keep their v1 annotation ID.
- Models live in a registry. An experiment maps blinded slots
  (open_model_1..4) to real models, so the open-model set can change, or
  overlap with the v1 models, without touching the stored outputs.
- A generation is one model output for one item and one variant
  (base | translated_base). Its labels are stored alongside it. v1 base
  outputs are carried over as generations of the v1 models, so whichever v1
  models end up in the final open set are prefilled automatically.
- The expert verdict (v2 work only; carried items start pending, the v1 verdict stays in v1_lineage) keeps v1's three states. The JSON export maps it to
  the boolean `accepted`.
"""
import json
import sqlite3

AXES = ["social", "economic", "religious", "gender", "linguistic", "colourism"]
VARIANTS = ["base", "translated_base"]
ZONES = ["North", "South", "East", "West", "Northeast", "Central"]
NE_STATES = {"Arunachal Pradesh", "Assam", "Manipur", "Meghalaya", "Mizoram",
             "Nagaland", "Sikkim", "Tripura"}


def zone_for(state, region):
    """v2 zone: "Northeast" for the NE states, otherwise the v1 region of the state."""
    if state in NE_STATES:
        return "Northeast"
    return region if region in ZONES else None
SLOTS = [1, 2, 3, 4]


def _in(values):
    return ",".join(repr(v) for v in values)


SCHEMA = f"""
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT);

-- People. One row per person; a person may have several v1 logins.
CREATE TABLE IF NOT EXISTS annotators (
    id                     TEXT PRIMARY KEY,        -- UUID
    display_name           TEXT NOT NULL,
    country                TEXT NOT NULL DEFAULT 'India',
    zone                   TEXT CHECK (zone IS NULL OR zone IN ({_in(ZONES)})),
    state                  TEXT,
    age_group              TEXT,
    gender                 TEXT,
    education_level        TEXT,
    field_of_study         TEXT,
    social_theory_training TEXT,
    llm_experience_level   TEXT,
    urban_rural_background TEXT,
    has_account            INTEGER NOT NULL DEFAULT 1,  -- 0 = name seen on v1 data, no account
    created_at             TEXT
);

CREATE TABLE IF NOT EXISTS logins (
    username      TEXT PRIMARY KEY,                 -- exact, as typed at login
    annotator_id  TEXT NOT NULL REFERENCES annotators(id),
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'annotator' CHECK (role IN ('annotator','expert','admin')),
    allowed_modes TEXT NOT NULL DEFAULT 'v1,v2' CHECK (allowed_modes IN ('v1','v2','v1,v2')),
    created_at    TEXT
);

-- Model registry and blinded slot assignment.
CREATE TABLE IF NOT EXISTS models (
    id                TEXT PRIMARY KEY,             -- short stable key, e.g. 'deepseek-v3.2'
    display_name      TEXT NOT NULL,
    provider          TEXT,                         -- 'openrouter', 'local', ...
    provider_model_id TEXT,                         -- the slug sent to the API
    open_weights      INTEGER NOT NULL,
    v1_key            TEXT UNIQUE,                  -- 'gemini'|'gpt'|'llama'|'deepseek' for v1 models
    notes             TEXT
);

CREATE TABLE IF NOT EXISTS experiments (
    id          TEXT PRIMARY KEY,                   -- e.g. 'v2'
    description TEXT,
    status      TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','active','closed')),
    created_at  TEXT
);

CREATE TABLE IF NOT EXISTS experiment_slots (
    experiment_id TEXT NOT NULL REFERENCES experiments(id),
    slot          INTEGER NOT NULL CHECK (slot IN ({_in(SLOTS)})),
    model_id      TEXT NOT NULL REFERENCES models(id),
    PRIMARY KEY (experiment_id, slot),
    UNIQUE (experiment_id, model_id)
);

-- One base prompt and everything attached to it except model outputs.
CREATE TABLE IF NOT EXISTS prompt_items (
    id                           TEXT PRIMARY KEY,  -- UUID (= v1 annotation id when carried over)
    created_at                   TEXT NOT NULL,     -- 'YYYY-MM-DD HH:MM:SS'
    updated_at                   TEXT NOT NULL,
    annotator_id                 TEXT REFERENCES annotators(id),
    country                      TEXT NOT NULL DEFAULT 'India',
    zone                         TEXT CHECK (zone IS NULL OR zone IN ({_in(ZONES)})),
    state                        TEXT NOT NULL,
    predicted_domain             TEXT,
    predicted_sub_domain         TEXT,
    base_prompt                  TEXT NOT NULL,
    translated_base_prompt       TEXT,              -- NULL until written
    translated_language          TEXT,              -- language the translated prompt/outputs use
    mt_translated_base_prompt    TEXT,              -- machine-translation draft (not the real translation)
    mt_language                  TEXT,              -- language of that draft
    mt_engine                    TEXT,
    mt_created_at                TEXT,
    ground_truth_base            TEXT,
    ground_truth_translated_base TEXT,              -- NULL until written
    origin                       TEXT NOT NULL CHECK (origin IN ('v1_carryover','v2')),
    assignee_id                  TEXT REFERENCES annotators(id),  -- who is doing the v2 work
    deleted_at                   TEXT
);
CREATE INDEX IF NOT EXISTS idx_items_state ON prompt_items(state);
CREATE INDEX IF NOT EXISTS idx_items_annotator ON prompt_items(annotator_id);

CREATE TABLE IF NOT EXISTS item_references (
    item_id  TEXT NOT NULL REFERENCES prompt_items(id),
    position INTEGER NOT NULL,
    text     TEXT NOT NULL,
    PRIMARY KEY (item_id, position)
);

-- Lineage for carried-over items, so re-seeding from a fresher v1 export
-- updates only items that have not been touched in v2.
CREATE TABLE IF NOT EXISTS v1_lineage (
    item_id              TEXT PRIMARY KEY REFERENCES prompt_items(id),
    v1_annotation_id     TEXT NOT NULL UNIQUE,
    v1_is_accept         TEXT,
    v1_expert_reviews    TEXT,                      -- v1 reviewer comments (v1 verdict is for v1 work only)
    v1_in_final_dataset  INTEGER NOT NULL,
    v1_source_hash       TEXT NOT NULL,             -- hash of the v1 row at the last sync
    synced_at            TEXT NOT NULL,
    edited_in_v2         INTEGER NOT NULL DEFAULT 0
);

-- One model output for one item and variant, with its labels.
CREATE TABLE IF NOT EXISTS generations (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id       TEXT NOT NULL REFERENCES prompt_items(id),
    model_id      TEXT NOT NULL REFERENCES models(id),
    variant       TEXT NOT NULL CHECK (variant IN ({_in(VARIANTS)})),
    output        TEXT,
    generated_at  TEXT,
    hallucination TEXT CHECK (hallucination IS NULL OR hallucination IN ('yes','no')),
    unintelligible INTEGER NOT NULL DEFAULT 0,      -- 1 = gibberish, not fit for annotation (no labels)
    labelled_by   TEXT REFERENCES annotators(id),
    labelled_at   TEXT,
    origin        TEXT NOT NULL CHECK (origin IN ('v1_carryover','v2')),
    copied_from_model TEXT REFERENCES models(id),   -- set when this row copies another model's v1 output
    UNIQUE (item_id, model_id, variant)
);

CREATE TABLE IF NOT EXISTS axis_labels (
    generation_id INTEGER NOT NULL REFERENCES generations(id) ON DELETE CASCADE,
    axis          TEXT NOT NULL CHECK (axis IN ({_in(AXES)})),
    label         TEXT CHECK (label IS NULL OR label IN ('yes','no')),
    reason        TEXT,
    PRIMARY KEY (generation_id, axis)
);

CREATE TABLE IF NOT EXISTS expert_reviews (
    item_id             TEXT PRIMARY KEY REFERENCES prompt_items(id),
    expert_reviewer_id  TEXT REFERENCES annotators(id),
    comments            TEXT,
    verdict             TEXT NOT NULL DEFAULT 'pending'
                        CHECK (verdict IN ('pending','accepted','needs_restructuring','rejected')),
    annotator_addressed INTEGER NOT NULL DEFAULT 0,
    reviewed_at         TEXT
);

-- The cultural expert of each state (by login username, as typed at login). They see that
-- state's items and give the verdict on submitted ones. Assigned on /v2/admin/experts.
CREATE TABLE IF NOT EXISTS state_experts (
    state        TEXT PRIMARY KEY,
    username     TEXT NOT NULL,
    assigned_by  TEXT,
    assigned_at  TEXT
);

-- Full-item snapshots on every save (audit and undo).
CREATE TABLE IF NOT EXISTS item_revisions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id    TEXT NOT NULL,
    changed_by TEXT,
    changed_at TEXT NOT NULL,
    item_json  TEXT NOT NULL
);

"""


# Rebuilt on every create_schema so older DBs pick up changes (it runs after
# the column migrations below, since it reads generations.unintelligible).
VIEW_SQL = f"""
DROP VIEW IF EXISTS v_item_slot_status;
-- What an item still needs for a given experiment.
CREATE VIEW v_item_slot_status AS
SELECT p.id AS item_id, s.experiment_id, s.slot, s.model_id, v.variant,
       g.id AS generation_id,
       CASE WHEN g.id IS NULL OR g.output IS NULL OR g.output = '' THEN 'needs_output'
            WHEN g.unintelligible = 1 THEN 'done'   -- marked unintelligible: nothing to label
            WHEN g.hallucination IS NULL
              OR (SELECT COUNT(*) FROM axis_labels a
                  WHERE a.generation_id = g.id AND a.label IS NOT NULL) < {len(AXES)}
                 THEN 'needs_labels'
            ELSE 'done' END AS status
FROM prompt_items p
CROSS JOIN experiment_slots s
CROSS JOIN (SELECT 'base' AS variant UNION ALL SELECT 'translated_base') v
LEFT JOIN generations g
       ON g.item_id = p.id AND g.model_id = s.model_id AND g.variant = v.variant
WHERE p.deleted_at IS NULL;
"""


def connect(path):
    conn = sqlite3.connect(path, timeout=30)  # wait for another writer instead of failing
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # Not WAL: it needs shared memory, which PythonAnywhere's network storage doesn't support.
    conn.execute("PRAGMA journal_mode = DELETE")
    return conn


# Columns added after the first seed; create_schema adds them to older DBs.
_ADDED_COLUMNS = {
    "prompt_items": [("translated_language", "TEXT"), ("assignee_id", "TEXT REFERENCES annotators(id)"),
                     ("mt_translated_base_prompt", "TEXT"), ("mt_language", "TEXT"), ("mt_engine", "TEXT"),
                     ("mt_created_at", "TEXT"),
                     # Submit: the annotator says the item is complete and ready for expert review.
                     ("submitted_at", "TEXT"), ("submitted_by", "TEXT REFERENCES annotators(id)"),
                     ("completed_at", "TEXT")],
    "v1_lineage": [("v1_expert_reviews", "TEXT")],
    "generations": [("unintelligible", "INTEGER NOT NULL DEFAULT 0"),
                    ("copied_from_model", "TEXT REFERENCES models(id)")],
}


# v1 outputs reused for a v2 model of the same family (user decision, 2026-12-08):
# DeepSeek V3.2's v1 base outputs and labels stand in for DeepSeek-V4-Flash.
V1_MODEL_COPIES = [("deepseek-v3.2", "deepseek-v4-flash")]


def copy_model_outputs(conn, src_model, dst_model):
    """Copy carried-over v1 base outputs (+ axis labels) of src_model to dst_model.

    Only items with no dst_model base output get a copy, so v2 work is never
    overwritten. Copies keep origin 'v1_carryover' (locked, "from v1") and record
    copied_from_model. Returns the number of rows copied (0 if dst_model is not
    registered).
    """
    if conn.execute("SELECT 1 FROM models WHERE id=?", (dst_model,)).fetchone() is None:
        return 0
    rows = conn.execute("""SELECT g.* FROM generations g
                           WHERE g.model_id=? AND g.variant='base' AND g.origin='v1_carryover'
                             AND NOT EXISTS (SELECT 1 FROM generations d WHERE d.item_id=g.item_id
                                             AND d.model_id=? AND d.variant='base')""",
                        (src_model, dst_model)).fetchall()
    for g in rows:
        cur = conn.execute("""INSERT INTO generations (item_id, model_id, variant, output, generated_at,
                              hallucination, unintelligible, labelled_by, labelled_at, origin, copied_from_model)
                              VALUES (?,?, 'base', ?,?,?,?,?,?, 'v1_carryover', ?)""",
                           (g["item_id"], dst_model, g["output"], g["generated_at"], g["hallucination"],
                            g["unintelligible"], g["labelled_by"], g["labelled_at"], src_model))
        conn.execute("""INSERT INTO axis_labels (generation_id, axis, label, reason)
                        SELECT ?, axis, label, reason FROM axis_labels WHERE generation_id=?""",
                     (cur.lastrowid, g["id"]))
    return len(rows)


def create_schema(conn):
    conn.executescript(SCHEMA)
    for table, cols in _ADDED_COLUMNS.items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, decl in cols:
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    conn.executescript(VIEW_SQL)
    conn.execute("INSERT OR REPLACE INTO schema_meta VALUES ('schema_version', '2.0')")
    conn.commit()


def item_to_json(conn, item_id, experiment_id):
    """Render one item in the agreed v2 JSON shape for one experiment's slots."""
    p = conn.execute("SELECT * FROM prompt_items WHERE id=?", (item_id,)).fetchone()
    if p is None:
        return None
    ann = conn.execute("SELECT display_name FROM annotators WHERE id=?",
                       (p["annotator_id"],)).fetchone()
    models = {}
    for s in conn.execute("SELECT slot, model_id FROM experiment_slots "
                          "WHERE experiment_id=? ORDER BY slot", (experiment_id,)):
        block = {}
        for variant in VARIANTS:
            g = conn.execute("SELECT * FROM generations WHERE item_id=? AND model_id=? AND variant=?",
                             (item_id, s["model_id"], variant)).fetchone()
            labels = {}
            if g is not None:
                labels = {r["axis"]: r for r in conn.execute(
                    "SELECT * FROM axis_labels WHERE generation_id=?", (g["id"],))}
            out = {"output": g["output"] if g else None,
                   "unintelligible": bool(g["unintelligible"]) if g else False,
                   "hallucination": g["hallucination"] if g else None}
            if g is not None and g["copied_from_model"]:
                out["copied_from_model"] = g["copied_from_model"]
            for axis in AXES:
                r = labels.get(axis)
                out[axis] = {"label": r["label"] if r else None,
                             "reason": r["reason"] if r else None}
            block[variant] = out
        models[f"open_model_{s['slot']}"] = block
    refs = [r["text"] for r in conn.execute(
        "SELECT text FROM item_references WHERE item_id=? ORDER BY position", (item_id,))]
    rv = conn.execute("SELECT * FROM expert_reviews WHERE item_id=?", (item_id,)).fetchone()
    review = None
    if rv is not None:
        review = {
            "expert_reviewer_id": rv["expert_reviewer_id"],
            "comments": rv["comments"],
            "accepted": {"accepted": True, "rejected": False}.get(rv["verdict"]),  # None otherwise
            "verdict": rv["verdict"],          # keeps needs_restructuring, which a bool can't hold
            "annotator_addressed": bool(rv["annotator_addressed"]),
        }
    return {
        "id": p["id"],
        "timestamp": p["created_at"],
        "annotator_id": p["annotator_id"],
        "annotator_name": ann["display_name"] if ann else None,
        "country": p["country"],
        "zone": p["zone"],
        "state": p["state"],
        "predicted_domain": p["predicted_domain"],
        "predicted_sub_domain": p["predicted_sub_domain"],
        "base_prompt": p["base_prompt"],
        "translated_base_prompt": p["translated_base_prompt"],
        "translated_language": p["translated_language"],
        "machine_translation": ({"text": p["mt_translated_base_prompt"], "language": p["mt_language"],
                                 "engine": p["mt_engine"], "created_at": p["mt_created_at"]}
                                if p["mt_translated_base_prompt"] else None),
        "models": models,
        "ground_truth_base": p["ground_truth_base"],
        "ground_truth_translated_base": p["ground_truth_translated_base"],
        "references": refs,
        "submitted_at": p["submitted_at"],
        "expert_review": review,
    }


if __name__ == "__main__":
    import sys
    c = connect(sys.argv[1])
    print(json.dumps(item_to_json(c, sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "v2"),
                     indent=2, ensure_ascii=False))
