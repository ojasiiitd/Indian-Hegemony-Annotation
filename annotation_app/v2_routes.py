"""Routes for the v2 (translated base prompt) mode, mounted at /v2."""
from functools import wraps

from datetime import datetime
from urllib.parse import parse_qs, urlencode

from flask import Blueprint, Response, abort, jsonify, redirect, render_template, request, session, url_for

import v2_admin
import v2_store
import v2_translate
from config import ALL_STATES
from v2_config import CARRYOVER_OPEN_STATES, STATE_LANGUAGES, V2_DB_PATH, V2_DEBUG_MODEL_NAMES, languages_for

v2_bp = Blueprint("v2", __name__, url_prefix="/v2")


def _user():
    return session.get("user") or {}


def v2_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        user = _user()
        if not user:
            return redirect(url_for("auth.login"))
        conn = v2_store.connect()
        try:
            if "v2" not in v2_store.allowed_modes(conn, user):
                abort(403, description="Translated mode isn't enabled for your account.")
            return f(conn, *args, **kwargs)
        finally:
            conn.close()
    return wrapper


def admin_only(f):
    @wraps(f)
    def wrapper(conn, *args, **kwargs):
        if _user().get("role") != "admin":
            abort(403)
        return f(conn, *args, **kwargs)
    return wrapper


@v2_bp.context_processor
def inject_debug_flags():
    # DEBUG (temporary): lets v2 templates show real model names. Remove with V2_DEBUG_MODEL_NAMES.
    return {"debug_model_names": V2_DEBUG_MODEL_NAMES, "mt_engine_label": v2_translate.engine_label}


@v2_bp.app_context_processor
def inject_modes():
    user = _user()
    if not user:
        return {"user_modes": [], "expert_states": []}
    try:
        conn = v2_store.connect()
        try:
            return {"user_modes": v2_store.allowed_modes(conn, user),
                    "expert_states": v2_store.expert_states(conn, user)}
        finally:
            conn.close()
    except Exception as e:  # never break v1 pages over the v2 database
        print("[v2] could not read modes:", e)
        return {"user_modes": ["v1"], "expert_states": []}


# ---------------------------------------------------------------- annotator

@v2_bp.route("/")
@v2_required
def queue(conn):
    user = _user()
    is_admin = user.get("role") == "admin"
    person = v2_store.person_id_for(conn, user)
    conn.commit()
    if not is_admin:
        # Annotators see the v2 items they created, plus (in CARRYOVER_OPEN_STATES) the
        # v1-accepted carried-over items of their own state.
        # Carried items someone else has claimed are hidden from other annotators.
        open_items, carried_mine = v2_store.carryover_queue(conn, user, person)
        mine = carried_mine + v2_store.list_items(conn, creator_id=person, origin="v2")
        return render_template("v2/queue.html", mine=mine, open_items=open_items, others=[], state=None,
                               states=[], creator=None, creators=[], n_slots=len(v2_store.slots(conn)),
                               db_path=V2_DB_PATH, is_admin=False, user_state=user.get("state"),
                               show_carryover=user.get("state") in CARRYOVER_OPEN_STATES)
    # Admin: state filter ("all" = every state) and created-by filter.
    state_arg = request.args.get("state")
    state = None if (state_arg in (None, "all")) else state_arg
    creator = request.args.get("creator") or None
    items = v2_store.list_items(conn, state=state, creator_id=creator, limit=None if state else 300)
    mine = [i for i in items if i["assignee_id"] == person]
    open_items = [i for i in items if i["assignee_id"] is None]
    return render_template("v2/queue.html", mine=mine, open_items=open_items,
                           others=[i for i in items if i["assignee_id"] not in (None, person)],
                           state=state, states=ALL_STATES,
                           creator=creator, creators=v2_store.creators(conn, state),
                           n_slots=len(v2_store.slots(conn)), db_path=V2_DB_PATH, is_admin=is_admin,
                           user_state=user.get("state"))


@v2_bp.route("/annotate", methods=["GET", "POST"])
@v2_required
def new_item(conn):
    user = _user()

    def page(form, error=None):
        state = v2_store.new_item_state(user, form.get("state") or request.args.get("state"))
        return render_template("v2/annotate.html", item=None, error=error, form=form,
                               slots=v2_store.slots(conn), editable=True, user=user,
                               new_state=state, languages=languages_for(state),
                               all_states=ALL_STATES if user.get("role") == "admin" else None,
                               state_languages=STATE_LANGUAGES)

    if request.method == "POST":
        try:
            item_id = v2_store.save_item(conn, request.form, user)
        except ValueError as e:
            return page(request.form, str(e)), 400
        _embed_new_prompt(item_id, v2_store.new_item_state(user, request.form.get("state")),
                          request.form.get("base_prompt"))
        return _after_save(conn, item_id, user)
    return page({})


@v2_bp.route("/annotate/<item_id>", methods=["GET", "POST"])
@v2_required
def edit_item(conn, item_id):
    user = _user()
    item = v2_store.get_item(conn, item_id)
    if item is None:
        abort(404)
    person = v2_store.person_id_for(conn, user)
    if not v2_store.can_view(item, person, user):
        abort(403, description="You can only open translated items you created, or accepted v1 items from your state that no other annotator has started.")
    editable = v2_store.can_edit(item, person, user)
    error = None
    if request.method == "POST":
        if not editable:
            abort(403, description="You can't edit this item.")
        if user.get("role") != "admin" and item["origin"] == "v1_carryover" and not v2_store.claim_item(conn, item_id, person):
            conn.rollback()
            abort(409, description="Another annotator started working on this item first.")
        try:
            v2_store.save_item(conn, request.form, user, item_id=item_id)
            return _after_save(conn, item_id, user)
        except ValueError as e:
            error = str(e)
    submit_state = request.args.get("submit")
    return render_template("v2/annotate.html", item=item, form={}, slots=v2_store.slots(conn),
                           editable=editable, languages=item["languages"], user=user, error=error,
                           saved=request.args.get("saved") == "1", submitted_now=submit_state == "ok",
                           submit_problems=(v2_store.completion_problems(conn, item_id)
                                            if submit_state == "missing" and editable else None))


def _after_save(conn, item_id, user):
    """After a save: with the Submit button, also submit for review if the item is complete."""
    if request.form.get("action") != "submit":
        return redirect(url_for("v2.edit_item", item_id=item_id, saved=1))
    missing = v2_store.submit_item(conn, item_id, user)
    return redirect(url_for("v2.edit_item", item_id=item_id, saved=1, submit="missing" if missing else "ok"))


@v2_bp.route("/generate", methods=["POST"])
@v2_required
def generate(conn):
    data = request.get_json(silent=True) or {}
    prompt = (data.get("prompt") or "").strip()
    if not prompt:
        return jsonify({"error": "Prompt is empty"}), 400
    try:
        text = v2_store.generate(conn, data.get("slot"), data.get("variant"), prompt, data.get("language"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 502
    return jsonify({"text": text})


@v2_bp.route("/translate", methods=["POST"])
@v2_required
def translate(conn):
    """Machine-translation draft of a base prompt; the annotator must check it."""
    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    if not text:
        return jsonify({"error": "Base prompt is empty"}), 400
    try:
        out = v2_translate.machine_translate(text, (data.get("language") or "").strip())
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"Machine translation failed: {e}"}), 502
    return jsonify({"text": out, "engine": v2_translate.ENGINE,
                    "engine_label": v2_translate.engine_label(v2_translate.ENGINE)})


def _embed_new_prompt(item_id, state, base_prompt):
    """Add a new v2 base prompt to the same-state similarity index (best effort)."""
    try:
        from prompt_similarity import upsert_prompt_embedding_for_record
        upsert_prompt_embedding_for_record({"id": item_id, "state": state, "prompts": {"base": base_prompt}})
    except Exception as e:
        print("[v2] embedding upsert failed:", e)


# ---------------------------------------------------------------- admin

ADMIN_PAGE_SIZE = 100


def _admin_filters(args):
    return {k: (args.get(k) or "").strip() for k in v2_admin.FILTER_KEYS}


def _filter_qs(filters, **extra):
    params = {k: v for k, v in {**filters, **extra}.items() if v not in ("", None)}
    return urlencode(params)


@v2_bp.route("/admin")
@v2_required
@admin_only
def admin_list(conn):
    filters = _admin_filters(request.args)
    rows = v2_admin.all_rows(conn)
    filtered = v2_admin.apply_filters(rows, filters)
    try:
        page = max(int(request.args.get("page", "1")), 1)
    except ValueError:
        page = 1
    # A single state is shown whole (a few hundred items at most); otherwise 100 a page.
    page_size = max(len(filtered), 1) if filters["state"] else ADMIN_PAGE_SIZE
    pages = max((len(filtered) + page_size - 1) // page_size, 1)
    page = min(page, pages)
    page_rows = filtered[(page - 1) * page_size: page * page_size]
    creators, assignees = v2_admin.people_options(rows)
    states = sorted({r["state"] for r in rows if r["state"]})  # only states that have items
    return render_template(
        "v2/admin_list.html", experts=v2_store.state_experts(conn),
        rows=page_rows, filters=filters, summary=v2_admin.summary(filtered),
        dashboard=v2_admin.dashboard(conn, rows), states=states, creators=creators, assignees=assignees,
        sorts=v2_admin.SORTS, completion=v2_admin.COMPLETION, verdict_labels=v2_admin.VERDICT_LABELS,
        page=page, pages=pages, page_size=page_size, total=len(filtered),
        qs=_filter_qs(filters), filtered_any=any(filters[k] for k in filters if k != "sort"),
        page_url=lambda p: f"{url_for('v2.admin_list')}?{_filter_qs(filters, page=p)}",
        quick_url=lambda **kw: f"{url_for('v2.admin_list')}?{_filter_qs({**filters, **kw})}",
        n_slots=len(v2_store.slots(conn)))


@v2_bp.route("/admin/export.<fmt>")
@v2_required
@admin_only
def admin_export(conn, fmt):
    """Export the filtered items in the agreed v2 JSON shape (JSONL) or flattened (CSV)."""
    filters = _admin_filters(request.args)
    ids = [r["id"] for r in v2_admin.apply_filters(v2_admin.all_rows(conn), filters)]
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if fmt == "jsonl":
        body = "".join(v2_admin.export_jsonl(conn, ids))
        return Response(body, mimetype="application/x-ndjson",
                        headers={"Content-Disposition": f'attachment; filename="v2_items_{stamp}.jsonl"'})
    if fmt == "csv":
        return Response(v2_admin.export_csv(conn, ids), mimetype="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="v2_items_{stamp}.csv"'})
    abort(404)


@v2_bp.route("/admin/item/<item_id>", methods=["GET", "POST"])
@v2_required
@admin_only
def admin_item(conn, item_id):
    item = v2_store.get_item(conn, item_id)
    if item is None:
        abort(404)
    back_qs = request.values.get("back", "")
    filters = _admin_filters(parse_qs_flat(back_qs))
    ordered = [r["id"] for r in v2_admin.apply_filters(v2_admin.all_rows(conn), filters)]
    pos = ordered.index(item_id) if item_id in ordered else -1
    prev_id = ordered[pos - 1] if pos > 0 else None
    next_id = ordered[pos + 1] if 0 <= pos < len(ordered) - 1 else None

    def item_url(i, **kw):
        return url_for("v2.admin_item", item_id=i, back=back_qs or None, **kw)

    if request.method == "POST":
        v2_store.save_review(conn, item_id, _user(), request.form.get("verdict"), request.form.get("comments"))
        if request.form.get("then") == "next" and next_id:
            return redirect(item_url(next_id, saved_prev=1))
        return redirect(item_url(item_id, saved=1))
    return render_template("v2/annotate.html", item=item, form={}, slots=v2_store.slots(conn), editable=False,
                           languages=item["languages"], user=_user(), admin_review=True,
                           saved=request.args.get("saved") == "1" or request.args.get("saved_prev") == "1",
                           verdicts=v2_store.VERDICTS, back_qs=back_qs,
                           back_url=f"{url_for('v2.admin_list')}?{back_qs}" if back_qs else url_for("v2.admin_list"),
                           prev_url=item_url(prev_id) if prev_id else None,
                           next_url=item_url(next_id) if next_id else None,
                           position=(pos + 1, len(ordered)) if pos >= 0 else None)


@v2_bp.route("/admin/experts", methods=["GET", "POST"])
@v2_required
@admin_only
def admin_experts(conn):
    """Choose the cultural expert of each state."""
    from auth import load_annotators
    accounts = sorted(({"username": a.get("username", ""), "state": a.get("state") or ""}
                       for a in load_annotators() if (a.get("username") or "").strip()),
                      key=lambda a: a["username"].casefold())
    names = {a["username"] for a in accounts}
    if request.method == "POST":
        state, username = request.form.get("state", ""), request.form.get("username", "")
        if state not in STATE_LANGUAGES or (username and username not in names):
            abort(400)
        v2_store.set_state_expert(conn, state, username, _user().get("username"))
        return redirect(url_for("v2.admin_experts", saved=state) + "#" + state.replace(" ", "_"))
    counts = {}
    for r in v2_admin.all_rows(conn):
        c = counts.setdefault(r["state"], {"items": 0, "submitted": 0, "awaiting": 0, "reviewed": 0})
        c["items"] += 1
        c["submitted"] += r["submitted"]
        c["awaiting"] += r["awaiting_review"]
        c["reviewed"] += r["verdict"] != "pending"
    empty = {"items": 0, "submitted": 0, "awaiting": 0, "reviewed": 0}
    states = sorted(STATE_LANGUAGES, key=lambda s: (s not in counts, s))
    return render_template("v2/admin_experts.html", states=states, counts=counts, empty=empty,
                           accounts=accounts, names=names, experts=v2_store.state_experts(conn),
                           saved=request.args.get("saved"))


# ---------------------------------------------------------------- state experts

EXPERT_VIEWS = {"awaiting": "Awaiting your review", "reviewed": "Reviewed", "submitted": "All submitted",
                "all": "All items"}


def _expert_rows(conn, state, view):
    rows = [r for r in v2_admin.all_rows(conn) if r["state"] == state]
    if view == "awaiting":
        rows = sorted((r for r in rows if r["awaiting_review"]), key=lambda r: r["submitted_at"])
    elif view == "reviewed":
        rows = sorted((r for r in rows if r["verdict"] != "pending"), key=lambda r: r["reviewed_at"] or "",
                      reverse=True)
    elif view == "submitted":
        rows = sorted((r for r in rows if r["submitted"]), key=lambda r: r["submitted_at"], reverse=True)
    else:
        rows = sorted(rows, key=lambda r: r["updated_at"] or r["created_at"] or "", reverse=True)
    return rows


def _expert_scope(conn):
    """(states, state, view) for the expert pages; 403 for anyone who isn't a state expert."""
    states = v2_store.expert_states(conn, _user())
    if not states:
        abort(403, description="You aren't the cultural expert of any state.")
    state = request.values.get("state")
    view = request.values.get("view")
    return states, (state if state in states else states[0]), (view if view in EXPERT_VIEWS else "awaiting")


@v2_bp.route("/review")
@v2_required
def expert_queue(conn):
    """A state expert's list of their state's items, submitted ones first."""
    if _user().get("role") == "admin":
        return redirect(url_for("v2.admin_list", submitted="awaiting") + "#results")
    states, state, view = _expert_scope(conn)
    counts = {v: len(_expert_rows(conn, state, v)) for v in EXPERT_VIEWS}
    return render_template("v2/expert_queue.html", states=states, state=state, view=view, views=EXPERT_VIEWS,
                           counts=counts, rows=_expert_rows(conn, state, view), n_slots=len(v2_store.slots(conn)),
                           verdict_labels=v2_admin.VERDICT_LABELS)


@v2_bp.route("/review/<item_id>", methods=["GET", "POST"])
@v2_required
def expert_item(conn, item_id):
    """A state expert reviews one item of their state: Accepted, Needs restructuring or Rejected."""
    states, _, view = _expert_scope(conn)
    item = v2_store.get_item(conn, item_id)
    if item is None:
        abort(404)
    if item["state"] not in states:
        abort(403, description="You can only review items from the state you are the expert of.")
    user = _user()
    person = v2_store.person_id_for(conn, user)
    conn.commit()
    blocked = v2_store.expert_review_block(item, person)
    ordered = [r["id"] for r in _expert_rows(conn, item["state"], view)]
    pos = ordered.index(item_id) if item_id in ordered else -1
    prev_id = ordered[pos - 1] if pos > 0 else None
    next_id = ordered[pos + 1] if 0 <= pos < len(ordered) - 1 else None

    def item_url(i, **kw):
        return url_for("v2.expert_item", item_id=i, state=item["state"], view=view, **kw)

    if request.method == "POST":
        if blocked:
            abort(403, description=blocked)
        verdict = request.form.get("verdict")
        if verdict not in v2_store.EXPERT_VERDICTS:
            abort(400, description="Choose Accepted, Needs restructuring or Rejected.")
        v2_store.save_review(conn, item_id, user, verdict, request.form.get("comments"))
        # In the "awaiting" list the reviewed item drops out, so "next" is the item after it.
        if request.form.get("then") == "next" and next_id:
            return redirect(item_url(next_id, saved_prev=1))
        return redirect(item_url(item_id, saved=1))
    return render_template("v2/annotate.html", item=item, form={}, slots=v2_store.slots(conn), editable=False,
                           languages=item["languages"], user=user, admin_review=True, expert_review=True,
                           review_blocked=blocked, review_action=item_url(item_id),
                           saved=request.args.get("saved") == "1" or request.args.get("saved_prev") == "1",
                           verdicts=v2_store.EXPERT_VERDICTS,
                           back_url=url_for("v2.expert_queue", state=item["state"], view=view),
                           prev_url=item_url(prev_id) if prev_id else None,
                           next_url=item_url(next_id) if next_id else None,
                           position=(pos + 1, len(ordered)) if pos >= 0 else None)


def parse_qs_flat(qs):
    return {k: v[0] for k, v in parse_qs(qs or "").items()}


@v2_bp.route("/admin/access", methods=["GET", "POST"])
@v2_required
@admin_only
def admin_access(conn):
    if request.method == "POST":
        v2_store.set_allowed_modes(conn, request.form.get("username"), request.form.getlist("modes"))
        return redirect(url_for("v2.admin_access", saved=1))
    return render_template("v2/admin_access.html", logins=v2_store.list_logins(conn),
                           saved=request.args.get("saved") == "1")


def my_items_for_load_page(user):
    """v2 items to list on the v1 Load page (best effort; [] if v2 is unavailable)."""
    try:
        conn = v2_store.connect()
        try:
            if "v2" not in v2_store.allowed_modes(conn, user):
                return []
            if user.get("role") == "admin":
                return v2_store.list_items(conn, origin="v2", limit=200)
            person = v2_store.person_id_for(conn, user)
            conn.commit()
            _, carried_mine = v2_store.carryover_queue(conn, user, person)
            return carried_mine + v2_store.list_items(conn, creator_id=person, origin="v2", limit=500)
        finally:
            conn.close()
    except Exception as e:
        print("[v2] load-page listing failed:", e)
        return []
