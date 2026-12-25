import hashlib
import hmac
import mimetypes
import os
import secrets
from datetime import timedelta
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests as http_requests
from flask import Flask, Response, abort, jsonify, redirect, render_template, request, session, url_for

from analyzer import simulate_schedule
from ics_feed import calendar_name, parse_feed

app = Flask(__name__, static_folder=None)

# SECRET_KEY signs the session cookie, which backs the optional APP_PASSWORD
# login. With a known/guessable key that session can be forged (bypassing the
# gate), so a real value must be set in production.
_FLASK_DEBUG = os.environ.get("FLASK_DEBUG", "").lower() in {"1", "true", "yes"}
_SECRET_KEY = os.environ.get("SECRET_KEY")
if not _SECRET_KEY:
    if _FLASK_DEBUG:
        # Stable key for local dev so sessions survive reloads.
        _SECRET_KEY = "dev-secret-key-change-me"
    else:
        # No key configured in production: mint a strong random one so the session
        # can't be forged with a publicly-known key. Logins won't survive a
        # restart — preferable to a forgeable auth gate. Set SECRET_KEY to persist.
        _SECRET_KEY = secrets.token_hex(32)
        app.logger.critical(
            "SECRET_KEY is not set: generated a random ephemeral key. Any "
            "APP_PASSWORD login will reset on every restart. Set the SECRET_KEY "
            "environment variable to a long random value to persist it."
        )
app.secret_key = _SECRET_KEY
app.permanent_session_lifetime = timedelta(days=365)
# Session-cookie hardening + a request-body cap (defence-in-depth).
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=not _FLASK_DEBUG,  # HTTPS-only in prod; off for local http dev
    MAX_CONTENT_LENGTH=2 * 1024 * 1024,      # 2 MB cap on request bodies
)
STATIC_DIR = Path(app.root_path) / "static"

PASSWORD = os.environ.get("APP_PASSWORD", "").strip()


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------

def password_required():
    return bool(PASSWORD)


def is_logged_in():
    return not password_required() or session.get("logged_in")


# ---------------------------------------------------------------------------
# Static file helper
# ---------------------------------------------------------------------------

def safe_static_response(filename, mimetype=None):
    target = (STATIC_DIR / filename).resolve()
    static_root = STATIC_DIR.resolve()
    if not str(target).startswith(str(static_root)) or not target.is_file():
        abort(404)

    try:
        data = target.read_bytes()
    except OSError as error:
        app.logger.warning("Could not read static file %s: %s", target, error)
        abort(404)

    content_type = mimetype or mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    response = Response(data, mimetype=content_type)
    # Tag every asset with a content hash and require revalidation. Browsers then
    # get a cheap 304 when nothing changed and a fresh 200 the moment a file
    # changes — so a stale (un-bumped) ?v= query can never serve an old asset.
    response.set_etag(hashlib.sha256(data).hexdigest())
    response.cache_control.no_cache = True
    return response.make_conditional(request)


# ---------------------------------------------------------------------------
# Hooks
# ---------------------------------------------------------------------------

@app.after_request
def set_security_and_cache_headers(response):
    # Defence-in-depth headers on every response. No CSP is set: the UI relies on
    # inline event handlers, so a script-src policy would break it without a
    # refactor — the XSS sinks are fixed at the source instead.
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if response.mimetype in {
        "text/html",
        "application/javascript",
        "application/manifest+json",
        "text/css",
        "application/json",
    }:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


# ---------------------------------------------------------------------------
# Auth routes
# ---------------------------------------------------------------------------

@app.route("/login", methods=["GET", "POST"])
def login():
    if not password_required():
        return redirect(url_for("index"))
    if request.method == "POST":
        if hmac.compare_digest(request.form.get("password", ""), PASSWORD):
            session["logged_in"] = True
            return redirect(url_for("index"))
        return render_template("login.html", error="Wrong password")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---------------------------------------------------------------------------
# Main app route
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    if not is_logged_in():
        return redirect(url_for("login"))
    return render_template("index.html")


@app.route("/privacy")
def privacy():
    # Public (no login gate) so users can always reach it.
    return render_template("privacy.html")


# ---------------------------------------------------------------------------
# Static routes
# ---------------------------------------------------------------------------

@app.route("/manifest.webmanifest")
def webmanifest():
    return safe_static_response("manifest.webmanifest", "application/manifest+json")


@app.route("/service-worker.js")
def service_worker():
    return safe_static_response("service-worker.js", "application/javascript")


@app.route("/static/<path:filename>", endpoint="static")
def static_files(filename):
    return safe_static_response(filename)


# ---------------------------------------------------------------------------
# OT simulator
# ---------------------------------------------------------------------------

@app.route("/simulate", methods=["POST"])
def simulate():
    if not is_logged_in():
        return {"error": "Unauthorized"}, 403
    data = request.json or {}
    schedule = data.get("schedule", [])
    result = simulate_schedule(schedule)
    return jsonify({"pay": result["pay"], "type": result["type"] if result["pay"] > 0 else ""})


# ---------------------------------------------------------------------------
# Calendar sync (iCal URL — fetched and parsed server-side)
# ---------------------------------------------------------------------------

MAX_FEED_BYTES = 10 * 1024 * 1024
MAX_FEED_REDIRECTS = 5
ALLOWED_FEED_DOMAINS = ("google.com", "outlook.com", "office365.com", "live.com", "icloud.com")


class FeedNotAllowed(Exception):
    """The URL, or somewhere it redirected to, is not a supported calendar host."""


def _feed_url_allowed(url):
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and any(
        host.endswith("." + domain) for domain in ALLOWED_FEED_DOMAINS
    )


def _fetch_feed(url):
    """Download a feed, checking the host again on every redirect."""
    for _ in range(MAX_FEED_REDIRECTS + 1):
        if not _feed_url_allowed(url):
            raise FeedNotAllowed()
        with http_requests.get(
            url,
            timeout=15,
            headers={"User-Agent": "ABT-Overtime-Planner/1.0"},
            allow_redirects=False,
            stream=True,
        ) as resp:
            if resp.is_redirect:
                url = urljoin(url, resp.headers["Location"])
                continue
            resp.raise_for_status()
            data = bytearray()
            for chunk in resp.iter_content(65536):
                data += chunk
                if len(data) > MAX_FEED_BYTES:
                    raise ValueError("calendar feed is too large")
            # iCalendar is UTF-8 by definition; requests would guess Latin-1 when
            # the header has no charset and garble titles such as "Coppélia".
            return data.decode("utf-8-sig", errors="replace")
    raise ValueError("too many redirects")


# POST only: a feed URL is a secret, and a query string ends up in access logs.
@app.route("/gcal/ics-pull", methods=["POST"])
def gcal_ics_pull():
    if not is_logged_in():
        return {"error": "Unauthorized"}, 403
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return {"error": "Invalid request"}, 400
    url = str(body.get("url") or "").strip()
    if url.lower().startswith("webcal://"):
        url = "https://" + url[len("webcal://"):]
    try:
        text = _fetch_feed(url)
        if "BEGIN:VCALENDAR" not in text:
            return {"error": "That link did not return a calendar. Check the iCal URL."}, 502
        return jsonify({
            "calendar": calendar_name(text),
            "events": parse_feed(text, body.get("start"), body.get("end")),
        })
    except FeedNotAllowed:
        return {"error": "Only Google, Outlook, or iCloud iCal URLs are supported"}, 400
    except http_requests.exceptions.Timeout:
        return {"error": "Timed out fetching iCal URL"}, 504
    except Exception as exc:
        # Never log the exception text: requests puts the secret URL in it.
        status = getattr(getattr(exc, "response", None), "status_code", None)
        app.logger.error("ICS pull error: %s (status %s)", type(exc).__name__, status)
        return {"error": "Could not fetch iCal URL"}, 502


# ---------------------------------------------------------------------------

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=_FLASK_DEBUG)
