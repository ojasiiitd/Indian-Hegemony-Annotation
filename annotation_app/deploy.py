"""
Auto-deploy endpoint for PythonAnywhere.

GitHub sends a signed `push` webhook here. If the push is to the deploy branch,
we fast-forward the server's git checkout and touch the WSGI file, which makes
PythonAnywhere reload the web app.

Configure in accounts/apikeys.json on the server (gitignored):
  "DEPLOY_WEBHOOK_SECRET": "<same secret as in the GitHub webhook settings>",
  "DEPLOY_WSGI_PATH":      "/var/www/hegemony_pythonanywhere_com_wsgi.py"   (optional)
  "DEPLOY_BRANCH":         "main"                                          (optional)

If DEPLOY_WEBHOOK_SECRET is missing (e.g. on a local machine), the endpoint
returns 404 and does nothing.
"""
import hashlib
import hmac
import os
import subprocess
from datetime import datetime

from flask import Blueprint, abort, jsonify, request

from config import BASE_DIR, KEYS

deploy_bp = Blueprint("deploy", __name__)

REPO_DIR = BASE_DIR.parent
DEFAULT_WSGI_PATH = "/var/www/hegemony_pythonanywhere_com_wsgi.py"
DEPLOY_LOG_PATH = BASE_DIR / "data" / "deploy.log"


def _log(message):
    try:
        DEPLOY_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with DEPLOY_LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(f"[{datetime.utcnow().isoformat()}] {message}\n")
    except OSError:
        pass
    print(f"[deploy] {message}")


def _valid_signature(secret, payload, signature_header):
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def _git(*args):
    return subprocess.run(
        ["git", "-C", str(REPO_DIR), *args],
        capture_output=True,
        text=True,
        timeout=60,
    )


@deploy_bp.route("/deploy/github-webhook", methods=["POST"])
def github_webhook():
    secret = str(KEYS.get("DEPLOY_WEBHOOK_SECRET") or "").strip()
    if not secret:
        abort(404)

    if not _valid_signature(secret, request.get_data(), request.headers.get("X-Hub-Signature-256")):
        _log("Rejected webhook: bad signature")
        abort(403)

    event = request.headers.get("X-GitHub-Event", "")
    if event == "ping":
        return jsonify({"ok": True, "message": "pong"})
    if event != "push":
        return jsonify({"ok": True, "message": f"Ignored event '{event}'"})

    branch = str(KEYS.get("DEPLOY_BRANCH") or "main").strip()
    payload = request.get_json(silent=True) or {}
    if payload.get("ref") != f"refs/heads/{branch}":
        return jsonify({"ok": True, "message": f"Ignored push to {payload.get('ref')}"})

    before = _git("rev-parse", "HEAD").stdout.strip()
    pull = _git("pull", "--ff-only", "origin", branch)
    if pull.returncode != 0:
        _log(f"git pull failed (HEAD {before[:8]}): {pull.stderr.strip() or pull.stdout.strip()}")
        return jsonify({
            "ok": False,
            "error": "git pull failed; site not reloaded",
            "detail": (pull.stderr or pull.stdout).strip(),
        }), 500

    after = _git("rev-parse", "HEAD").stdout.strip()
    if after == before:
        _log(f"Already up to date at {after[:8]}")
        return jsonify({"ok": True, "message": "Already up to date", "commit": after})

    wsgi_path = str(KEYS.get("DEPLOY_WSGI_PATH") or DEFAULT_WSGI_PATH).strip()
    try:
        os.utime(wsgi_path, None)
        reloaded = True
    except OSError as e:
        reloaded = False
        _log(f"Pulled {before[:8]} -> {after[:8]} but could not touch {wsgi_path}: {e}")

    if reloaded:
        _log(f"Deployed {before[:8]} -> {after[:8]}; reload triggered")

    return jsonify({
        "ok": reloaded,
        "message": "Deployed" if reloaded else "Pulled but reload failed",
        "from": before,
        "to": after,
    }), (200 if reloaded else 500)
