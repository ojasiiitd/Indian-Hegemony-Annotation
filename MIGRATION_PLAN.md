# Plan: move from Google Sheets to SQLite

Status: **lossless SQLite archive built and verified (2026-12-01). The website is not connected to it.** The new site's schema is still to be designed.

## 1. Inputs and what we know about them

| Source | Rows | Notes |
|---|---|---|
| Sheet1 (snapshot 2026-11-30) | 2,109 rows, 2,107 unique IDs | Source of truth for annotations |
| `Final_Annotator_Data/` (10 states, 11 CSVs) | 1,773 rows, 1,721 unique IDs | Curated final research set; same 124-column `HEADERS` schema. `compiled_data.zip` is a byte-identical copy of the CSVs. |
| `iaa_reviews.db` (prod dump) | 300 completed reviews | 297 annotations, all of them in the final set |
| `inter_annotator_review_assignments.json` | 300 assignments | Matches the review DB exactly |
| `annotators.json` | 109 accounts | |
| `data/drafts/*_notes.db` | 76 DBs | |
| `data/drafts/*.json` | 4,733 drafts | |
| `prompt_embeddings.json` | 2,028 items | |

### Final data vs Sheet1 (checked 2026-12-01)

- **Every final ID is in Sheet1.** The union by ID is therefore Sheet1's 2,107 IDs; the final set adds no rows.
- **Duplicates inside the final set:**
  - 50 IDs appear in both `GJ/gujarat_final_all.csv` and `GJ/manorath_all.csv` (identical content), giving 150 unique for Gujarat.
  - 2 IDs repeat inside the JK file. These are the same 2 IDs duplicated in Sheet1 (`6b8b44eb…`, `7d93ae81…`); the copies differ only in `expert_reviews` (one is empty).
- **Timestamps:** 240 differ only by format (Excel rewrote ISO as `YYYY-MM-DD H:MM:SS`). 19 are later in Sheet1, because edits overwrite `timestamp` (known bug 5).
- **28 rows differ in content:**

  | Rows | State | Difference | Which is newer |
  |---|---|---|---|
  | 20 | WB | `isAccept` empty in final, `yes` in Sheet1 | Sheet1 (accepted after the export) |
  | 4 | AP (1), BR (3) | Reasons and labels rewritten, 24–78 cells each | Sheet1 (re-edited after admin feedback, Aug 2026) |
  | 1 | BR | `expert_reviews` text reworded | Sheet1 |
  | 3 | MH | 8 `*_hallucination` cells are `no` in final, blank in Sheet1 | Final (looks like researchers filled defaults) |

- 2 peer-reviewed annotations now have `isAccept = no`. Their verdict changed after review.

**Outputs** (gitignored, in `annotation_app/data/union_20261201/`):
- `union_sheet1_plus_final.csv`: Sheet1 deduplicated (the fuller copy of each duplicate ID kept), plus `in_final_dataset`, `final_source_files` and `final_content_differs`
- `final_dataset_deduped.csv`: the 1,721 final rows, one per ID
- `final_vs_sheet1_cell_diffs.csv`: every differing cell
- `_summary.json`

### Decisions (defaults applied in the archive; revisit when designing the new schema)

1. **Live vs final for the 28 differing rows.** The archive keeps both: `annotations` holds the live Sheet1 values, and `source_rows` (source `final`) holds the frozen final values. `final_dataset.differs_from_sheet1` lists the columns that differ.
2. **The 3 MH hallucination fills.** Not copied into live. They stay in the frozen final rows.
3. **Duplicate IDs (`6b8b44eb…`, `7d93ae81…`).** The copy with more non-empty cells (the one with `expert_reviews`) is in `annotations`. Both copies stay in `source_rows`.

### Other data quirks found during the import

- One Sheet1 row's `id` has a trailing newline (`ece829be…`). `annotations.id` is stripped; `id_raw` keeps the original.
- Three West Bengal annotators have two accounts each, one with a trailing space (the import prints which). The new schema needs a rule for merging accounts like these.
- 63 of the 76 notes DBs are empty; 138 notes across 13 users.
- The app's `_row_map_to_record` is lossy: it folds hallucination and present to yes/no and drops impact text when present is `no`. Any future import must read raw cells, not go through it.

## 2. Status: lossless archive built (2026-12-01)

**Direction change:** the current website stays on Google Sheets and is **not** connected to SQL. The updated site will get its own new schema. This step therefore builds a staging archive that holds all production data losslessly, so the new schema can be filled from it without touching Sheets again.

- Script: `annotation_app/scripts/import_to_sqlite.py` (stdlib `sqlite3`, no new dependency; refuses to overwrite an existing output)
- Output: `annotation_app/data/archive_20261201.db` (gitignored, 237 MB, mostly drafts and embeddings)

```bash
python annotation_app/scripts/import_to_sqlite.py \
  --sheet1-csv annotation_app/data/sheet_snapshot_20261130_2245/Sheet1.csv \
  --final-dir "../Final_Annotator_Data" \
  --dump annotation_app/data/prod_dump_20261130 \
  --out annotation_app/data/archive_20261201.db
```

### Archive tables

| Table | Rows | Contents |
|---|---|---|
| `source_rows` | 2,109 + 1,773 | Every Sheet1 and final CSV row as raw JSON, duplicates included |
| `annotations` | 2,107 | One per unique ID; raw meta, prompts, ground truth, review fields |
| `outputs` | 16,856 | annotation × model × kind; text, raw hallucination |
| `hegemony_labels` | 101,136 | output × axis; raw present, impact |
| `final_dataset` | 1,721 | Final-set membership, source files, columns differing from Sheet1 |
| `annotators` | 109 | All signup fields and the password hash |
| `iaa_reviews` | 300 | Copied verbatim with the original table definition |
| `review_assignments` | 300 | From the assignments JSON, with raw and normalised usernames |
| `notes` | 138 | Merged from the per-user DBs |
| `drafts` | 4,733 | Draft JSON as text |
| `prompt_embeddings` | 2,028 | Vectors as JSON text |
| `import_meta` | | Inputs and run time |

### Checks the script runs (all pass)

- Row counts for every table match their sources.
- **Exact round trip:** each Sheet1 row rebuilt from `annotations`/`outputs`/`hegemony_labels` equals the original, cell for cell.
- Every peer review and assignment points at a known annotation.
- Every completed review has a matching assignment.
- Every final ID exists in Sheet1.

## 3. Next steps

1. **Design the new schema** for the updated site, once its requirements are settled. Map it from the archive tables above, not from Sheets.
2. Write `archive → new schema` as a second repeatable script, with its own count checks.
3. At cutover, rerun both scripts on **fresh** dumps (the live Sheet1, the server zip, `annotators.json`). The counts in this file will be stale by then; the scripts compare against their inputs, not against hardcoded numbers.
4. Rehearse in a fresh clone, then cut over as in the CLAUDE.md deployment plan. The Sheet becomes a read-only archive.

## 4. Risks

- **PythonAnywhere and SQLite:** works with one web worker on local disk. Keep the DB out of git and back it up on a schedule (`sqlite3 .backup`).
- **The archive holds password hashes and personal details.** It lives under the gitignored `annotation_app/data/` and must never be committed.

## 5. v2 schema (base + translated base, 4 open models), set up 2026-12-01

The identity prompts are dropped and replaced by a translated base prompt and a translated ground truth. v1 identity data stays in the archive.

### Files

| File | Purpose |
|---|---|
| `annotation_app/v2_schema.py` | DDL, `create_schema()`, and `item_to_json()`, which renders the agreed JSON shape for an experiment |
| `annotation_app/scripts/seed_v2_from_archive.py` | archive → `data/portal_v2.db`; carries the base side over; can be re-run |
| `annotation_app/data/portal_v2.db` | Seeded with v1 accepted + needs-restructuring items (1,572). Gitignored. |

### Tables

- `annotators` (one per person) and `logins` (each v1 username, exact, with its hash). The 3 duplicate West Bengal accounts become one person with two logins.
- `models`: the registry, with `open_weights` and `v1_key`.
- `experiments` and `experiment_slots`: slot 1–4 → model. This produces the `open_model_N` keys, and the UI shows "Model N", so blinding is kept.
- `prompt_items`: base prompt, translation, both ground truths, predicted domain and sub-domain, zone, state, `origin`.
- `item_references`: one row per reference.
- `generations`: item × model × variant (`base` | `translated_base`), with the output, hallucination and who labelled it.
- `axis_labels`: generation × axis (`colourism` replaces v1's `colorism`), with label and reason.
- `expert_reviews`: keeps the 3-state `verdict`. The JSON's boolean `accepted` can't represent `needs_restructuring`, so the export emits both.
- `v1_lineage`: v1 ID, v1 row hash, `edited_in_v2`. Re-seeding refreshes untouched items and never overwrites v2 edits.
- `item_revisions`: audit snapshots.
- `v_item_slot_status`: per item, slot and variant, `needs_output` | `needs_labels` | `done`. This drives the work queues.

### Why model outputs aren't stored by slot

The open-model set isn't final. Outputs are stored by **real model** and slots are only a mapping, so:
- every v1 base output (all 4 models) is carried over now
- once the set is fixed, any v1 model in it is prefilled automatically
- swapping a model later doesn't move any data

**Overlap is limited.** Of the v1 models only GPT-OSS-120B and DeepSeek V3.2 are open-weight; Gemini 3 Flash and GPT-5.2 are not. At most 2 of the 4 open slots can be prefilled from v1. With both chosen, 3,436 of 6,884 base slots are done (6 need labels: 3 items have a blank hallucination). Every `translated_base` slot needs new work.

### One site, two modes (switcher)

Annotators pick a mode with a switcher on the annotation page:

| | **Identity (v1, default)** | **Translated (v2)** |
|---|---|---|
| Second prompt | identity-primed prompt | translated base prompt |
| Models | the 4 v1 models (Gemini 3 Flash, GPT-5.2, GPT-OSS-120B, DeepSeek V3.2) | the 4 slots of the active v2 experiment |
| Ground truth | one (English) | base (English) + translated (regional language) |
| Saved to | Sheets, through the existing v1 path, unchanged | `portal_v2.db` |
| Axes | the same 6 | the same 6 |

Rules that keep the two stores from getting mixed up:

1. **An item's mode is fixed when it's created.** The mode is stored on the draft and the record. Loading an existing item sets the mode from the record and locks the switcher. The switcher only chooses the mode for **new** items.
2. **Switching with unsaved work** asks first ("save draft / discard"). The form never carries fields across modes.
3. **The mode is always visible:** a coloured banner ("Identity · v1" / "Translated · v2") and the page title change with it, so nobody labels the wrong schema.
4. **Everyone can use both modes** (decided 2026-12-01). The per-annotator `allowed_modes` flag defaults to `v1,v2`; admins can still restrict someone on `/v2/admin/access`.
5. **One-way flow still applies.** A new identity-mode item, once accepted, reaches v2 through the periodic seed (base side only). v2 never writes to v1.
6. **The load page lists both stores** with a mode badge. The admin review and peer-review queues are separate per mode, because the questions differ.

How the code would be split:
- **Shared:** login and session; the prompt-similarity check (it embeds base prompts only, so it can search both stores); the LLM call wrapper (it takes a model registry entry instead of hardcoded keys).
- **Per mode:** a storage adapter with the same interface, `get(id)`, `save(record)`, `list(filters)`:
  - `V1SheetsStore` wraps today's `sheets.py`/`storage.py` code as-is
  - `V2SqliteStore` uses `v2_schema`
  - routes pick the adapter by the item's mode
- **Templates:** one output-block component, parameterised by the variant list (`base`/`identity` or `base`/`translated_base`) and the model list. This replaces the hardcoded model and axis lists in `annotate.html`/`review.html`.

v1 identity data keeps going to Sheets until v1 work ends. Moving v1 to SQLite as well would mean fixing the known Sheet bugs in a live path, which isn't worth it for a mode that's winding down. When it ends, run the archive import one last time and make the Sheet read-only.

### Translated-mode annotation page

- **Base column, prefilled slots:** show the carried-over output and labels read-only, with a "from v1" badge. An "edit" toggle unlocks them and records a revision.
- **Base column, empty slots** (new models): generate, then label, as in v1.
- **Translated column:** the annotator writes the translated base prompt (and later the translated ground truth), generates 4 outputs and labels them.
- **Entry points:** admins continue carried-over items from the queue (any state, from `v_item_slot_status`); everyone can create a new item (a fresh base prompt, `origin='v2'`), and annotators see only their own.
- **Admin review:** the same 3-state verdict as v1, per item.

### Decided (2026-12-01)

- **Identity prompts are not part of v2 at all.** Identity mode never attaches to a v2 item; it only creates v1 items in Sheets. v1 identity data stays in the archive.
- **No interim home for the mode setting.** Data that arrives before cutover (new annotations, new accounts) will be shared as fresh dumps and synced with the archive import and v2 seed before final deployment. `allowed_modes` goes straight into the v2 `logins` table at cutover.

### Decided (2026-12-02)

- **Slot order:** GPT-OSS-120B and DeepSeek V3.2 keep their v1 numbers (Model 3 and 4); the new open models take slots 1–2.
- **Seeding scope:** v1 items accepted or needing restructuring (1,572). The seed's `--prune` drops items that leave this scope unless they were edited in v2.
- **Carried-over labels** are kept as they are on the base side; translated annotations start empty.
- **`predicted_domain` / `predicted_sub_domain`** stay blank.
- **Visibility:** carried-over items are admin-only, and admins add their translations. Annotators see only the v2 items they create, plus their own v1 annotations as before.

### Still to decide

- **Final open-model set.** Add rows to `models` and set `experiment_slots`, then switch the experiment to `active`.
- **Peer review (IAA) for v2:** not in the schema yet; add it once the protocol is set.

