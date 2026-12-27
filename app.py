"""
Storybooks starring your child: Jack and the Beanstalk, or Little Red Riding Hood. MCON 368.

  POST /api/books                 photo + story + About Me -> charges $0.99, starts the book in the background
  GET  /api/books/<id>            progress: stage, every page's status, attempts and score (polled by the page)
  GET  /api/books/<id>/pdf        the finished PDF (stored, so it downloads instantly, also on a later visit)
  /wallet                         balance, add funds (Stripe test mode), refunds, history, cost per book
  /characters                     the character bible, straight from the database
  /admin                          (owner only) draw the shared bible and pre-made scenes

Secrets (OPENAI_API_KEY, STRIPE_SECRET_KEY, GOOGLE_CLIENT_ID/SECRET, SECRET_KEY, DATABASE_URL) come from the
environment only. See stories.py for how a book is made, pipeline.py for the generation engine.
"""

import gc
import hmac
import io
import json
import logging
import os
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from functools import wraps

from authlib.integrations.flask_client import OAuth
from flask import Flask, Response, abort, jsonify, redirect, render_template, request, session, url_for
from PIL import Image
from werkzeug.middleware.proxy_fix import ProxyFix

import billing
import book_pdf
import checks
import db
import lifestory
import lulu
import pipeline
import stories as S

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("beanstalk")

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)   # Render terminates HTTPS
app.secret_key = os.environ.get("SECRET_KEY") or os.urandom(32)        # set SECRET_KEY on Render!
app.config.update(
    MAX_CONTENT_LENGTH=100 * 1024 * 1024,          # life-story uploads; a book photo is held to 20 MB below
    MAX_FORM_MEMORY_SIZE=20 * 1024 * 1024,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=bool(os.environ.get("RENDER")),
    PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 30,                       # stay signed in 30 days
)

# ---------------------------------------------------------------------------
# Google sign-in (OpenID Connect)
# ---------------------------------------------------------------------------
oauth = OAuth(app)
oauth.register(
    "google",
    client_id=os.environ.get("GOOGLE_CLIENT_ID"),
    client_secret=os.environ.get("GOOGLE_CLIENT_SECRET"),
    server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
    client_kwargs={"scope": "openid email profile"},
)
DEV_LOGIN = os.environ.get("DEV_LOGIN") == "1" and not os.environ.get("RENDER")  # local testing only
# Optional shared password sign-in (e.g. for the professor or testers without Google).
# The password lives only in the environment, never in the public repo. Unset = feature off.
LOGIN_PASSWORD = os.environ.get("LOGIN_PASSWORD", "")
ADMINS = {e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()}
# Test sign-in for the class's AI reviewer (/grader). The key lives only in the environment (GRADER_KEY), never in
# the repo or a page. The right key signs in one fixed, ordinary account: never an admin, no per-user hourly limits,
# and its balance is topped up with test credit at each sign-in so it can make and order books without a card.
GRADER_KEY = os.environ.get("GRADER_KEY", "")
GRADER_SUB, GRADER_EMAIL, GRADER_NAME = "grader:ai", "ai-grader@beanstalk.invalid", "AI Grader"
GRADER_CREDIT = int(os.environ.get("GRADER_CREDIT_CENTS", "10000"))   # topped up to this at each sign-in


def current_user_id():
    return session.get("uid")


def current_user():
    uid = current_user_id()
    return db.get_user(uid) if uid else None


def login_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if not current_user_id():
            return error("Please sign in first.", 401)
        return fn(*a, **kw)
    return wrapper


def is_admin(user):
    if user and (user.get("email") or "").lower() == GRADER_EMAIL:
        return False                                   # the grader account is always an ordinary user
    return bool(user) and ((user.get("email") or "").lower() in ADMINS or DEV_LOGIN)   # DEV_LOGIN: local only


def is_grader(uid):
    u = db.get_user(uid) if uid else None
    return bool(u) and (u.get("email") or "").lower() == GRADER_EMAIL


def admin_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if not is_admin(current_user()):
            abort(404)
        return fn(*a, **kw)
    return wrapper


# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------
class Limiter:
    """Sliding one-hour window, kept in memory (resets when Render restarts the app)."""

    def __init__(self, limit):
        self.limit, self.hits, self.lock = limit, defaultdict(deque), threading.Lock()

    def take(self, key):
        now = time.time()
        with self.lock:
            q = self.hits[key]
            while q and now - q[0] > 3600:
                q.popleft()
            if len(q) >= self.limit:
                return False, 0, int(3600 - (now - q[0])) + 1
            q.append(now)
            return True, self.limit - len(q), 0

    def refund(self, key):
        with self.lock:
            if self.hits[key]:
                self.hits[key].pop()


books_per_user = Limiter(int(os.environ.get("BOOKS_PER_HOUR", "6")))
books_site = Limiter(int(os.environ.get("SITE_BOOKS_PER_HOUR", "30")))
failed_logins = Limiter(10)   # wrong passwords per address per hour
failed_grader = Limiter(30)   # wrong grader keys per address per hour


def take_limit(limiter, uid):
    """A per-user hourly limit; the grader test account is exempt so repeated tests never get blocked."""
    if is_grader(uid):
        return True, limiter.limit, 0
    return limiter.take(uid)


def minutes(sec):
    m = max(1, round(sec / 60))
    return f"{m} minute{'s' if m != 1 else ''}"


def error(msg, code=400, **extra):
    return jsonify({"error": msg, **extra}), code


def clean_details(src):
    return {
        "child_name": " ".join(str(src.get("child_name", "")).split())[:40],
        "age": " ".join(str(src.get("age", "")).split())[:20],
        "likes": str(src.get("likes", "")).strip()[:300],
        "about": str(src.get("about", "")).strip()[:600],
    }


def jpeg_response(raw, cache="private, max-age=86400"):
    if raw is None:
        abort(404)
    return Response(raw, mimetype="image/jpeg", headers={"Cache-Control": cache})


def scenes_ready():
    have, _ = db.scene_status()
    return {k: all(f"{k}:{n}" in have for n in range(0, 21)) for k in S.STORY_KEYS}


# Books whose background job died with a restart: mark them failed and give the $0.99 back.
def _recover():
    for book_id in db.stale_running_books(time.time() - 600):
        b = db.get_book_internal(book_id)
        pipeline.fail_book(book_id, b["user_id"], "The server restarted while this book was being made. "
                                                  "Your $0.99 has been refunded; please make it again.")


def _drop_text_only_portraits():
    for story, key in S.TEXT_ONLY:
        db.delete_bible(story, key)


try:
    _drop_text_only_portraits()
    _recover()
    db.stale_life_work(time.time() + 1)
except Exception as e:  # never block startup
    log.warning("recover FAIL %s", e)


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------
@app.get("/")
def index():
    user = current_user()
    if current_user_id() and not user:          # stale cookie (e.g. database was reset)
        session.clear()
    return render_template("index.html", user=user, fake=pipeline.FAKE, dev_login=DEV_LOGIN,
                           password_login=bool(LOGIN_PASSWORD), stories=S.STORIES, ready=scenes_ready(),
                           balance=billing.money(db.balance(user["id"])) if user else None,
                           admin=is_admin(user), price=billing.money(billing.BOOK_PRICE),
                           hero_pages={k: len(v) for k, v in S.HERO_PAGES.items()})


@app.get("/wallet")
def wallet_page():
    user = current_user()
    if not user:
        return redirect(url_for("index"))
    note, bad = None, False
    if request.args.get("paid"):
        try:
            got = billing.confirm_checkout(user["id"], request.args["paid"])
            note = f"Added {billing.money(got)} to your balance." if got else "That payment hasn't gone through."
            bad = not got
        except Exception as e:
            note, bad = f"Couldn't confirm the payment with Stripe: {str(e)[:120]}", True
    elif request.args.get("err"):
        note, bad = request.args["err"][:160], True          # e.g. an amount outside $1-$200; escaped by Jinja
    elif request.args.get("cancelled"):
        note = "Payment cancelled. Nothing was charged."
    try:                                   # recover any paid checkout that wasn't credited
        found = billing.reconcile(user["id"], request.host_url.rstrip("/"))
        if found:
            note = f"Added {billing.money(found)} to your balance from a payment that hadn't been credited yet."
            bad = False
    except Exception as e:
        log.warning("reconcile FAIL %s", str(e)[:200])
    return render_template("wallet.html", user=user, note=note, bad=bad, amounts=billing.AMOUNTS,
                           money=billing.money, fake_stripe=billing.FAKE, admin=is_admin(user),
                           price=billing.money(billing.BOOK_PRICE), balance=billing.money(db.balance(user["id"])))


@app.get("/characters")
def characters_page():
    rows = {}
    for k in S.STORY_KEYS:
        have = {r["key"]: r for r in db.get_bible(k)}
        rows[k] = [{"key": key, "name": name, "description": desc, "has": key in have,
                    "note": S.TEXT_ONLY_NOTE if S.text_only(k, key) else ("Not drawn yet." if key not in have else "")}
                   for key, (name, desc) in S.BIBLE[k].items()]
    return render_template("characters.html", user=current_user(), stories=S.STORIES, rows=rows,
                           hero=S.HERO, balance=billing.money(db.balance(current_user_id())) if current_user_id() else None)


@app.get("/admin")
@admin_required
def admin_page():
    return render_template("admin.html", user=current_user(), stories=S.STORIES, bible=S.BIBLE,
                           text_only=[f"{s}:{k}" for s, k in S.TEXT_ONLY],
                           balance=billing.money(db.balance(current_user_id())))


@app.get("/privacy")
def privacy():
    return render_template("privacy.html", updated="November 8, 2026", contact=os.environ.get("CONTACT_EMAIL", ""))


SAMPLE_PROMPT = ("A natural smartphone photo of a smiling six-year-old child, head and shoulders, facing the camera, "
                 "soft daylight, a plain living room behind. An ordinary, made-up child, not anyone real. "
                 "Realistic photo, not a drawing.")


@app.get("/sample-photo.jpg")
def sample_photo():
    """A made-up child's photo, for trying the app without a photo of your own. Drawn once by the image model
    (POST /api/admin/sample-photo) and kept in the database; until then, an AI-made adult from the persona tests."""
    img, _ = db.get_scene("sample", 0)
    if not img:
        with open(os.path.join(os.path.dirname(__file__), "samples", "sample-photo.jpg"), "rb") as fh:
            img = fh.read()
    return Response(img, mimetype="image/jpeg", headers={"Cache-Control": "no-cache"})


@app.post("/api/admin/sample-photo")
@admin_required
def make_sample_photo():
    """Owner only: draw the made-up child used by "Use a sample photo" (one image call, about 5 cents)."""
    try:
        img = pipeline.image_call([], SAMPLE_PROMPT, purpose="bible", label="sample photo",
                                  user_id=current_user_id(), quality="medium")
    except Exception as e:
        return error(f"The image model couldn't draw it: {str(e)[:200]}", 502)
    db.save_scene("sample", 0, img, pipeline.thumb(img), 1, None, {})
    return jsonify({"ok": True, "bytes": len(img)})


@app.get("/font/young-serif.ttf")
def font():
    with open(os.path.join(os.path.dirname(__file__), "fonts", "YoungSerif-Regular.ttf"), "rb") as fh:
        return Response(fh.read(), mimetype="font/ttf", headers={"Cache-Control": "public, max-age=604800"})


@app.get("/healthz")
def health():
    return "ok"


@app.get("/version")
def version():
    """Which commit is live (Render sets RENDER_GIT_COMMIT), so a test can tell a deploy has landed."""
    return (os.environ.get("RENDER_GIT_COMMIT") or "local")[:7]


# ---------------------------------------------------------------------------
# Sign-in
# ---------------------------------------------------------------------------
@app.get("/login")
def login():
    if DEV_LOGIN and request.args.get("dev"):
        uid = db.upsert_user("dev-" + request.args["dev"], f"{request.args['dev']}@example.com",
                             request.args["dev"].title(), None)
        session.permanent = True
        session["uid"] = uid
        return redirect(url_for("index"))
    try:
        return oauth.google.authorize_redirect(url_for("auth_callback", _external=True))
    except Exception as e:   # Google unreachable or credentials missing
        log.warning("login start FAIL err=%s", str(e)[:200])
        return redirect(url_for("index", login="failed"))


@app.post("/login/password")
def login_password():
    if not LOGIN_PASSWORD:
        abort(404)
    ip = (request.headers.get("X-Forwarded-For", "").split(",")[-1].strip() or request.remote_addr or "?")
    name = " ".join(str(request.form.get("name", "")).split())[:40]
    pw = str(request.form.get("password", ""))
    if not failed_logins.take(ip)[0]:
        return redirect(url_for("index", login="locked"))
    if len(name) < 2:
        failed_logins.refund(ip)
        return redirect(url_for("index", login="shortname"))
    if not hmac.compare_digest(pw.encode(), LOGIN_PASSWORD.encode()):
        log.warning("password login FAIL ip=%s name=%s", ip, name)
        if GRADER_KEY and hmac.compare_digest(pw.encode(), GRADER_KEY.encode()):
            failed_logins.refund(ip)
            _grader_sign_in()                         # the class key works here too: the AI Grader account
            return redirect(url_for("index"))
        return redirect(url_for("index", login="badpw"))
    failed_logins.refund(ip)              # only failed attempts count toward the lockout
    uid = db.upsert_user("pw:" + name.lower(), name, name, None)
    session.permanent = True
    session["uid"] = uid
    log.info("password login OK user=%s name=%s", uid, name)
    db.log_event(user_id=uid, action="login", ok=1, detail=f"password:{name}")
    return redirect(url_for("index"))


@app.get("/auth/callback")
def auth_callback():
    try:
        token = oauth.google.authorize_access_token()
        info = token.get("userinfo") or oauth.google.userinfo()
    except Exception as e:
        log.warning("login FAIL err=%s", e)
        return redirect(url_for("index", login="failed"))
    uid = db.upsert_user(info["sub"], info.get("email", ""), info.get("name", ""), info.get("picture"))
    session.permanent = True
    session["uid"] = uid
    log.info("login OK user=%s email=%s", uid, info.get("email"))
    db.log_event(user_id=uid, action="login", ok=1, detail=info.get("email", "")[:300])
    return redirect(url_for("index"))


@app.get("/grader")
def grader_page():
    return render_template("grader.html", user=current_user(), admin=False, error=None, balance=None)


@app.post("/grader")
def grader_login():
    ip = (request.headers.get("X-Forwarded-For", "").split(",")[-1].strip() or request.remote_addr or "?")
    key = str(request.form.get("key", "")).strip()
    if not GRADER_KEY:
        return render_template("grader.html", user=None, admin=False, balance=None,
                               error="Test sign-in isn't set up on this server."), 503
    if not failed_grader.take(ip)[0]:
        return render_template("grader.html", user=None, admin=False, balance=None,
                               error="Too many wrong keys. Try again in an hour."), 429
    if not hmac.compare_digest(key.encode(), GRADER_KEY.encode()):
        log.warning("grader login FAIL ip=%s", ip)
        session.clear()
        return render_template("grader.html", user=None, admin=False, balance=None,
                               error="That key is wrong. You are not signed in."), 401
    failed_grader.refund(ip)
    _grader_sign_in()
    return redirect(url_for("index"))


def _grader_sign_in():
    """Sign in the fixed AI Grader account. Its balance is topped back up to GRADER_CREDIT only when it has run low
    (under $40, enough for a print order), so the history isn't a new test-credit row at every sign-in."""
    uid = db.upsert_user(GRADER_SUB, GRADER_EMAIL, GRADER_NAME, None)
    bal = db.balance(uid)
    if bal < 4000:                                     # test credit, so ordering never needs a card
        db.post(uid, "grant", GRADER_CREDIT - bal, "Test credit for the AI Grader account (not real money)",
                ref=f"grader-credit-{int(time.time())}-{secrets.token_hex(3)}")
    session.clear()
    session.permanent = True
    session["uid"] = uid
    log.info("grader login OK user=%s", uid)
    db.log_event(user_id=uid, action="login", ok=1, detail="grader")


@app.get("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


# ---------------------------------------------------------------------------
# Books
# ---------------------------------------------------------------------------
def book_json(b):
    out = {k: b[k] for k in ("id", "story", "child_name", "age", "likes", "about", "status", "stage", "error",
                             "has_hero", "has_pdf", "hero_attempts", "hero_score", "hero_passed")}
    out["title"] = S.STORIES[b["story"]]["title"]
    end = b["done_at"] or time.time()
    out["elapsed"] = round(end - b["started_at"], 1) if b["started_at"] else None
    pages = []
    for p in b["pages"]:
        t = S.page_by_n(b["story"], p["n"])
        pages.append({**p, "text": t["text"], "premade": not t["hero"], "layout": t["layout"],
                      "cover": p["n"] == 0})
    out["pages"] = pages
    out["timing"] = {k: round(v, 1) for k, v in pipeline.timings.get(b["id"], {}).items()}
    done = sum(1 for p in pages if p["status"] == "done")
    out["done_pages"] = done
    if b["status"] == "running" and pages and b["stage"] == "Painting the pages":
        painting = [p for p in pages if p["status"] in ("painting", "checking")]
        retry = [p for p in painting if (p["attempts"] or 0) > 1]
        todo = [p for p in pages if not p["premade"]]
        done_todo = sum(1 for p in todo if p["status"] == "done")
        premade = len(pages) - len(todo)
        out["stage"] = (f"Painting and checking pages: {done_todo} of {len(todo)} done"
                        + (f", repainting {len(retry)}" if retry else "")
                        + (f" ({premade} pre-made scenes are ready)" if premade else ""))
    return out


@app.get("/api/books")
@login_required
def books_list():
    rows = db.list_books(current_user_id())
    for r in rows:
        r["title"] = S.STORIES[r["story"]]["title"]
        r["seconds"] = round(r["done_at"] - r["started_at"]) if r["done_at"] and r["started_at"] else None
        r["created_at"] = r["created_at"].isoformat() if r["created_at"] else None
    return jsonify(rows)


@app.get("/api/books/<int:book_id>")
@login_required
def book_get(book_id):
    b = db.get_book(current_user_id(), book_id)
    if not b:
        return error("Book not found.", 404)
    # "Running" but no job behind it (the server restarted): close it now and refund, don't leave it hanging.
    if b["status"] == "running" and not pipeline.is_running(book_id) and time.time() - (b["started_at"] or 0) > 20:
        pipeline.fail_book(book_id, current_user_id(), "The server restarted while this book was being made, so it "
                                                      "stopped. Your $0.99 has been put back in your balance; please "
                                                      "make it again.")
        b = db.get_book(current_user_id(), book_id)
    return jsonify(book_json(b))


@app.post("/api/books/<int:book_id>/cancel")
@login_required
def book_cancel(book_id):
    b = db.get_book(current_user_id(), book_id)
    if not b:
        return error("Book not found.", 404)
    if b["status"] != "running":
        return error("This book isn't being made right now.", 409)
    pipeline.cancel_book(book_id, current_user_id())
    return jsonify({"ok": True})


@app.post("/api/books")
@login_required
def book_create():
    t0 = time.time()                      # the clock starts when the photo arrives
    uid = current_user_id()
    story = request.form.get("story", "")
    if story not in S.STORIES:
        return error("Choose a story first.")
    if not scenes_ready().get(story):
        return error("This story's pictures are still being prepared. Please try the other story, or come back soon.", 503)
    if (request.content_length or 0) > 20 * 1024 * 1024:
        return error("That photo is too large. Try a smaller one (under 20 MB).", 413)
    f = request.files.get("photo")
    if not f:
        return error("Add a photo first.")
    try:
        photo = pipeline.to_input(f.read(), 1024)
    except Exception:
        return error("That file isn't a readable image. Use a JPG, PNG or WEBP photo.")
    details = clean_details(request.form)
    try:
        checks.check_details(details, uid)      # before any charge: nothing unprintable gets made
    except checks.Refused as e:
        return error(str(e), field="details")
    if db.balance(uid) < billing.BOOK_PRICE:
        return error(f"A book costs {billing.money(billing.BOOK_PRICE)} and your balance is "
                     f"{billing.money(db.balance(uid))}. Add funds to make this book.", 402, need_funds=True)
    ok, _, wait = take_limit(books_per_user, uid)
    if not ok:
        return error(f"You've made {books_per_user.limit} books this hour. Try again in about {minutes(wait)}.", 429)
    if not books_site.take("site")[0]:
        books_per_user.refund(uid)
        return error("The site is very busy right now. Please try again in a little while.", 429)

    book_id = db.create_book(uid, story, details, t0)
    charge = billing.charge_book(uid, book_id, S.STORIES[story]["title"])
    if charge is None:                    # balance changed in the meantime: nothing taken, nothing made
        db.delete_book(uid, book_id)
        books_per_user.refund(uid)
        return error(f"Your balance is {billing.money(db.balance(uid))}, short of the "
                     f"{billing.money(billing.BOOK_PRICE)} a book costs. Add funds to continue.", 402, need_funds=True)
    db.update_book(book_id, charge_id=charge)
    pipeline.start_book(book_id, uid, photo)
    log.info("book %s started story=%s user=%s", book_id, story, uid)
    return jsonify({"id": book_id, "balance": billing.money(db.balance(uid))})


@app.post("/api/check-details")
@login_required
def check_details_api():
    """The page asks as soon as the name and details are typed, so the answer is ready (and cached) before upload."""
    try:
        checks.check_details(clean_details(request.get_json(silent=True) or {}), current_user_id())
    except checks.Refused as e:
        return jsonify({"ok": False, "message": str(e)})
    return jsonify({"ok": True})


@app.delete("/api/books/<int:book_id>")
@login_required
def book_delete(book_id):
    if pipeline.is_running(book_id):
        return error("This book is still being made. Delete it once it's finished.", 409)
    if not db.delete_book(current_user_id(), book_id):
        return error("Book not found.", 404)
    return jsonify({"ok": True})


@app.get("/api/books/<int:book_id>/thumb/<int:n>")
@login_required
def page_thumb(book_id, n):
    # ?v= is the page's last change, so a versioned thumbnail never changes: let the browser keep it.
    cache = "private, max-age=86400" if request.args.get("v") else "private, no-cache"
    return jpeg_response(db.page_image(current_user_id(), book_id, n, thumb=True), cache)


@app.get("/api/books/<int:book_id>/page/<int:n>")
@login_required
def page_full(book_id, n):
    cache = "private, max-age=86400" if request.args.get("v") else "private, no-cache"
    return jpeg_response(db.page_image(current_user_id(), book_id, n), cache)


@app.get("/api/books/<int:book_id>/hero")
@login_required
def hero_img(book_id):
    return jpeg_response(db.get_blob(current_user_id(), book_id, "hero"))


@app.get("/api/books/<int:book_id>/pdf")
@login_required
def pdf(book_id):
    b = db.get_book(current_user_id(), book_id)
    raw = db.get_blob(current_user_id(), book_id, "pdf") if b else None
    if raw is None:
        return error("That book's PDF isn't ready.", 404)
    name = ("".join(ch for ch in (b["child_name"] or "") if ch.isalnum()) or "My") + "-" + \
        S.STORIES[b["story"]]["title"].replace(" ", "")
    return Response(raw, mimetype="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{name}.pdf"'})


# ---------------------------------------------------------------------------
# Money
# ---------------------------------------------------------------------------
@app.get("/api/wallet")
@login_required
def wallet_api():
    uid = current_user_id()
    hist = db.history(uid)
    refunds = db.list_refunds(uid)
    out_hist = []
    for r in hist:
        row = {k: r[k] for k in ("id", "kind", "amount_cents", "balance_cents", "book_id", "note")}
        row["at"] = r["at"].isoformat() if r["at"] else None
        row["amount"] = billing.money(r["amount_cents"])
        row["balance"] = billing.money(r["balance_cents"])
        left = billing.refundable(uid, r) if r["kind"] in ("deposit", "book") else 0     # once per row: each is a few queries
        row["refundable"] = billing.money(left) if r["kind"] in ("deposit", "book") else None
        row["can_refund"] = left > 0
        out_hist.append(row)
    out_ref = [{"id": r["id"], "kind": r["kind"], "ledger_id": r["ledger_id"], "amount": billing.money(r["amount_cents"]),
                "status": r["status"], "reason": r["reason"], "error": r["error"], "stripe_ref": r["stripe_ref"],
                "requested_at": r["requested_at"].isoformat() if r["requested_at"] else None,
                "processed_at": r["processed_at"].isoformat() if r["processed_at"] else None} for r in refunds]
    rep = db.cost_report()
    return jsonify({"balance": billing.money(db.balance(uid)), "balance_cents": db.balance(uid),
                    "history": out_hist, "refunds": out_ref, "cost": rep, "price": billing.BOOK_PRICE / 100})


@app.post("/billing/checkout")
@login_required
def checkout():
    user = current_user()
    try:
        raw = (request.form.get("custom") or "").strip().lstrip("$").replace(",", "")
        if raw:                                       # "Other amount" in dollars, e.g. 30 or 28.99
            try:
                amount = int(round(float(raw) * 100))
            except ValueError:
                raise ValueError("Type an amount in dollars, like 30 or 28.99.")
        else:
            amount = int(request.form.get("amount", "0"))
        url = billing.start_checkout(user, amount, request.host_url.rstrip("/"))
    except ValueError as e:
        return redirect(url_for("wallet_page", cancelled=1, err=str(e)))
    except Exception as e:
        log.warning("checkout FAIL %s", e)
        return render_template("wallet.html", user=user, note=f"Stripe couldn't start the payment: {str(e)[:150]}",
                               bad=True, amounts=billing.AMOUNTS, money=billing.money, fake_stripe=billing.FAKE,
                               admin=is_admin(user), price=billing.money(billing.BOOK_PRICE),
                               balance=billing.money(db.balance(user["id"]))), 502
    return redirect(url, code=303)


@app.route("/billing/fake-checkout", methods=["GET", "POST"])
@login_required
def fake_checkout():
    if not billing.FAKE:
        abort(404)
    sid = request.values.get("session_id", "")
    if request.method == "POST":
        billing.fake_pay(sid)
        return redirect(url_for("wallet_page", paid=sid))
    s = billing._fake_sessions.get(sid)
    if not s:
        abort(404)
    return render_template("fake_checkout.html", sid=sid, amount=billing.money(s["amount"]))


@app.post("/api/refunds")
@login_required
def refund_request():
    data = request.get_json(silent=True) or {}
    try:
        rid = billing.request_refund(current_user_id(), int(data.get("ledger_id", 0)), str(data.get("reason", "")))
    except ValueError as e:
        return error(str(e))
    return jsonify({"id": rid})


@app.post("/api/refunds/<int:refund_id>/process")
@login_required
def refund_process(refund_id):
    try:
        amount = billing.process_refund(current_user_id(), refund_id)
    except ValueError as e:
        return error(str(e))
    return jsonify({"ok": True, "amount": billing.money(amount), "balance": billing.money(db.balance(current_user_id()))})


# ---------------------------------------------------------------------------
# Printed copies (Lulu Print API, sandbox): proof -> approve -> address -> price -> order
# ---------------------------------------------------------------------------
PRINT_MARGIN = int(os.environ.get("PRINT_MARGIN_CENTS", "800"))      # what we keep per printed book
US_STATES = set("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY "
                "NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY".split())


def _print_book(uid, book_id):
    """The book and its pictures, if it's finished and belongs to this user."""
    b = db.get_book(uid, book_id)
    if not b or b["status"] != "done":
        return None, None, None
    full = db.get_book_internal(book_id)
    return full, db.page_images_internal(book_id), db.get_blob(uid, book_id, "hero")


def _clean_address(d):
    a = {k: " ".join(str(d.get(k, "")).split())[:80] for k in
         ("name", "street1", "street2", "city", "state_code", "postcode", "phone_number")}
    a["state_code"] = a["state_code"].upper()
    a["country_code"] = "US"
    missing = [label for k, label in (("name", "the name"), ("street1", "the street address"), ("city", "the city"),
                                      ("state_code", "the state"), ("postcode", "the ZIP code"),
                                      ("phone_number", "a phone number (the carrier needs one)")) if not a[k]]
    if missing:
        raise ValueError("Add " + ", ".join(missing) + ".")
    if a["state_code"] not in US_STATES:
        raise ValueError("Use the two-letter state code, like NY. We ship within the US for now.")
    if not re.fullmatch(r"\d{5}(-\d{4})?", a["postcode"]):
        raise ValueError("The ZIP code should be 5 digits.")
    if len(re.sub(r"\D", "", a["phone_number"])) < 10:
        raise ValueError("The phone number needs at least 10 digits.")
    return a


def _price(quote_total_usd):
    """Our price: the printer's full cost (printing, shipping, fulfillment, tax) plus our margin, rounded up to
    the next $x.99."""
    cents = int(round(quote_total_usd * 100)) + PRINT_MARGIN
    return cents + (99 - cents % 100) % 100


def _quote_token(uid, book_id, a, level, price):
    msg = json.dumps([uid, book_id, a, level, price, int(time.time() // 1800)], sort_keys=True).encode()
    key = app.secret_key if isinstance(app.secret_key, bytes) else app.secret_key.encode()
    return hmac.new(key, msg, "sha256").hexdigest()


@app.get("/api/books/<int:book_id>/print-proof.pdf")
@login_required
def print_proof(book_id):
    b, images, hero = _print_book(current_user_id(), book_id)
    if not b:
        return error("That book isn't finished.", 404)
    raw = book_pdf.build_print_preview(b["story"], images, hero, b)
    return Response(raw, mimetype="application/pdf", headers={"Content-Disposition": "inline; filename=proof.pdf"})


@app.post("/api/books/<int:book_id>/print/quote")
@login_required
def print_quote(book_id):
    uid = current_user_id()
    if not lulu.configured():
        return error("Printed copies aren't switched on yet.", 503)
    b, _, _ = _print_book(uid, book_id)
    if not b:
        return error("That book isn't finished.", 404)
    d = request.get_json(silent=True) or {}
    level = d.get("shipping_level", "MAIL")
    if level not in lulu.SHIPPING_LEVELS:
        return error("Choose a shipping speed.")
    try:
        a = _clean_address(d.get("address") or {})
        checks.check_details({k: b[k] or "" for k in ("child_name", "age", "likes", "about")}, uid)
        q = lulu.cost(book_pdf.interior_page_count(), a, level)
    except (ValueError, checks.Refused) as e:
        return error(str(e))
    except lulu.LuluError as e:
        log.warning("lulu quote FAIL %s", e)
        extra = {"detail": str(e)[:400]} if is_admin(current_user()) else {}     # the owner sees Lulu's reason
        return error("The printer couldn't price that address. Check it and try again.", 502, **extra)
    price = _price(q["total"])
    return jsonify({"address": a, "shipping_level": level, "printer": {k: q[k] for k in
                    ("print", "shipping", "fulfillment", "tax", "total")}, "margin": billing.money(price - round(q["total"] * 100)),
                    "price_cents": price, "price": billing.money(price), "balance": billing.money(db.balance(uid)),
                    "token": _quote_token(uid, book_id, a, level, price)})


@app.post("/api/books/<int:book_id>/print/order")
@login_required
def print_order(book_id):
    uid = current_user_id()
    user = current_user()
    d = request.get_json(silent=True) or {}
    if d.get("approved") is not True:
        return error("Look through the proof and tick “I've checked every page” before ordering.")
    b, images, hero = _print_book(uid, book_id)
    if not b:
        return error("That book isn't finished.", 404)
    a, level, price = d.get("address") or {}, d.get("shipping_level"), int(d.get("price_cents") or 0)
    if not hmac.compare_digest(_quote_token(uid, book_id, a, level, price), str(d.get("token", ""))):
        return error("That price has expired. Get a new price and order again.", 409)
    charge = db.post(uid, "print", -price, f"Printed copy of book #{book_id}, shipped ({lulu.SHIPPING_LEVELS[level]})",
                     book_id=book_id, need_funds=True)
    if charge is None:
        return error(f"A printed copy is {billing.money(price)} and your balance is "
                     f"{billing.money(db.balance(uid))}. Add funds to order it.", 402, need_funds=True)
    token = secrets.token_urlsafe(32)
    order_id = db.create_order(user_id=uid, book_id=book_id, status="placing", shipping_level=level,
                               address=json.dumps(a), quote=json.dumps(d.get("quote") or {}), price_cents=price,
                               ledger_id=charge, file_token=token, approved_at=time.time())
    try:
        pages = book_pdf.interior_page_count()
        size = lulu.cover_size(pages)
        interior = book_pdf.build_print_interior(b["story"], images, hero, b)
        cover = book_pdf.build_print_cover(b["story"], images, hero, b, *(size or ()))
        db.update_order(order_id, interior=interior, cover=cover)
        del interior, cover, images
        gc.collect()                                  # the 512 MB server also paints books: free the files now
        base = request.host_url.rstrip("/")
        job = lulu.create_job(order_id, f"{S.STORIES[b['story']]['title']}, starring {b['child_name']}",
                              f"{base}/print-files/{order_id}/{token}/interior.pdf",
                              f"{base}/print-files/{order_id}/{token}/cover.pdf", a, level,
                              (user or {}).get("email") or "orders@example.com")
        db.update_order(order_id, lulu_id=str(job.get("id")), status=(job.get("status") or {}).get("name", "CREATED"))
        log.info("print order %s placed lulu=%s book=%s user=%s", order_id, job.get("id"), book_id, uid)
    except Exception as e:
        log.exception("print order %s failed", order_id)
        db.update_order(order_id, status="failed", error=str(e)[:400])
        db.post(uid, "reversal", price, f"Refund: printed copy of book #{book_id} could not be ordered",
                book_id=book_id, ref=f"print-reversal-{order_id}")
        return error("The printer didn't accept the order, so nothing was charged. Please try again later.", 502)
    o = db.get_order(uid, order_id) or {}
    return jsonify({"id": order_id, "balance": billing.money(db.balance(uid)), "status": o.get("status"),
                    "lulu_id": o.get("lulu_id"), "price": billing.money(price),
                    "shipping": lulu.SHIPPING_LEVELS.get(level, level),
                    "to": f"{a.get('name', '')}, {a.get('city', '')} {a.get('state_code', '')}", "book_id": book_id,
                    "at": time.time()})


@app.get("/api/admin/lulu-check")
@admin_required
def lulu_check():
    """Owner's check that the Lulu keys work and the product id is accepted: prices one copy to a test address."""
    a = {"name": "Test", "street1": "1 Main St", "city": "Brooklyn", "state_code": "NY", "postcode": "11201",
         "country_code": "US", "phone_number": "2125550100"}
    pod = request.args.get("pod") or lulu.POD_PACKAGE
    out = {"base": lulu.BASE, "configured": lulu.configured(), "pod": pod}
    try:
        old, lulu.POD_PACKAGE = lulu.POD_PACKAGE, pod
        try:
            q = lulu.cost(int(request.args.get("pages") or book_pdf.interior_page_count()), a, "MAIL")
        finally:
            lulu.POD_PACKAGE = old
        out.update(ok=True, quote={k: q[k] for k in ("print", "shipping", "fulfillment", "tax", "total")})
        if pod == lulu.POD_PACKAGE:
            out["cover_size_pt"] = lulu.cover_size(book_pdf.interior_page_count())
    except Exception as e:
        out.update(ok=False, error=str(e)[:600])
    return jsonify(out)


_refreshing = set()


def _refresh_orders(uid, orders):
    """Update orders' status from Lulu (at most once a minute each), off the request thread."""
    try:
        for o in orders:
            try:
                st = lulu.job_status(o["lulu_id"])
                db.update_order(o["id"], **({"status": st["name"]} if st.get("name") and st["name"] != o["status"]
                                            else {}))
            except Exception as e:
                log.warning("lulu status %s: %s", o["lulu_id"], e)
    finally:
        _refreshing.discard(uid)


@app.get("/api/print-orders")
@login_required
def print_orders():
    uid = current_user_id()
    out = []
    orders = db.list_orders(uid)
    stale = [o for o in orders if o["lulu_id"] and o["status"] not in ("SHIPPED", "CANCELED", "REJECTED", "failed")
             and time.time() - (o["updated_at"] or 0) > 60]
    if stale and uid not in _refreshing:              # ask the printer in the background; answer now, never wait on it
        _refreshing.add(uid)
        threading.Thread(target=_refresh_orders, args=(uid, stale), daemon=True).start()
    for o in orders:
        a = json.loads(o["address"] or "{}")
        out.append({"id": o["id"], "book_id": o["book_id"], "status": o["status"], "lulu_id": o["lulu_id"],
                    "shipping": lulu.SHIPPING_LEVELS.get(o["shipping_level"], o["shipping_level"]),
                    "price": billing.money(o["price_cents"] or 0), "error": o["error"],
                    "to": f"{a.get('name', '')}, {a.get('city', '')} {a.get('state_code', '')}",
                    "at": o["created_at"]})
    return jsonify(out)


@app.get("/print-files/<int:order_id>/<token>/<kind>.pdf")
def print_file(order_id, token, kind):
    """Where the printer downloads the files: no login, the order's secret token is the key."""
    if kind not in ("interior", "cover"):
        abort(404)
    raw = db.order_file(order_id, token, kind)
    if raw is None:
        abort(404)
    log.info("print file %s %s downloaded by %s", order_id, kind, request.headers.get("User-Agent", "")[:60])
    return Response(raw, mimetype="application/pdf")


# ---------------------------------------------------------------------------
# Character bible and pre-made scenes (images are shared art, not personal data)
# ---------------------------------------------------------------------------
@app.get("/bible/<story>/<key>.jpg")
def bible_img(story, key):
    return jpeg_response(db.bible_image(story, key), "public, max-age=3600")


@app.get("/scene/<story>/<int:n>.jpg")
def scene_img(story, n):
    w = request.args.get("w", type=int)
    if w:                                   # a sharp copy at the size the page shows it (e.g. the story picker)
        w = max(200, min(1536, w))
        key = (story, n, w)
        if key not in _sized:
            raw, _ = db.get_scene(story, n)
            if raw is None:
                abort(404)
            im = Image.open(io.BytesIO(raw)).convert("RGB")
            im.thumbnail((w, w))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=85, optimize=True)
            _sized[key] = buf.getvalue()
        return jpeg_response(_sized[key], "public, max-age=600")
    raw, _ = db.get_scene(story, n, thumb=request.args.get("full") != "1")
    return jpeg_response(raw, "public, max-age=3600")


_sized = {}   # resized scene images, cleared whenever the shared art is redrawn


@app.get("/api/bible")
def bible_api():
    """The character bible as stored in the database."""
    out = {}
    for k in S.STORY_KEYS:
        have = {r["key"] for r in db.get_bible(k)}
        out[k] = [{"key": key, "name": name, "description": desc,
                   "image": url_for("bible_img", story=k, key=key) if key in have else None,
                   "note": S.TEXT_ONLY_NOTE if S.text_only(k, key) else None}
                  for key, (name, desc) in S.BIBLE[k].items()]
    return jsonify(out)


@app.get("/api/admin/status")
@admin_required
def admin_status():
    have_scenes, have_bible = db.scene_status()
    st = pipeline.pregen_state
    return jsonify({"running": st["running"], "done": st["done"], "total": st["total"], "log": list(st["log"])[:60],
                    "scenes": have_scenes, "bible": list(have_bible), "cost": db.cost_report(),
                    "model": pipeline.IMAGE_MODEL, "quality": pipeline.QUALITY, "ipm": pipeline.IPM,
                    "failures": db.recent_failures()})


@app.post("/api/admin/pregen")
@admin_required
def admin_pregen():
    d = request.get_json(silent=True) or {}
    story = d.get("story")
    if story not in S.STORIES:
        return error("Unknown story.")
    only = d.get("only")
    if isinstance(only, list):
        only = [int(x) for x in only]
    _sized.clear()
    if not pipeline.start_pregen(story, only, bool(d.get("redo"))):
        return error("Already running.", 409)
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Life stories (RAG): pages about one person -> chunks -> 20 questions -> a story told only from the chunks
# ---------------------------------------------------------------------------
stories_per_user = Limiter(int(os.environ.get("LIFE_STORIES_PER_HOUR", "12")))
uploads_per_user = Limiter(int(os.environ.get("LIFE_UPLOADS_PER_HOUR", "40")))


def _owner_is_admin(c):
    u = db.get_user(c["user_id"])
    return bool(u and u["email"].lower() in ADMINS)


def _corpus_for(corpus_id, write=False):
    """The collection if this user may see it (their own, or an example made by the site owner); 404 otherwise."""
    c = db.get_corpus(corpus_id)
    uid = current_user_id()
    if not c:
        abort(404)
    if c["user_id"] == uid:
        return c
    if not write and _owner_is_admin(c):
        return c
    abort(404)


def corpus_json(c):
    docs = c["docs"]
    done = [d for d in docs if d["status"] == "done"]
    return {"id": c["id"], "person": c["person"], "status": c["status"], "stage": c["stage"],
            "mine": c["user_id"] == current_user_id(), "chunks": c["chunks"],
            "pages": sum(d["pages"] or 0 for d in done),
            "docs": [{"id": d["id"], "name": d["name"], "kind": d["kind"], "pages": d["pages"],
                      "real_pages": bool(d["real_pages"]), "chunks": d["chunks"], "status": d["status"],
                      "error": d["error"]} for d in docs],
            "stories": [{"slug": s["slug"], "status": s["status"], "stage": s["stage"],
                         "seconds": round(s["done_at"] - s["started_at"]) if s["done_at"] else None,
                         "started_at": s["started_at"]} for s in db.list_life_stories(c["id"])]}


@app.get("/life")
def life_page():
    user = current_user()
    if not user:
        return redirect(url_for("index"))
    return render_template("life.html", user=user, admin=is_admin(user), queries=[q for q, _ in lifestory.QUERIES],
                           balance=billing.money(db.balance(user["id"])))


@app.get("/api/life/corpora")
@login_required
def life_corpora():
    uid = current_user_id()
    mine = db.list_corpora(uid)
    examples = [c for c in db.list_corpora() if c["user_id"] != uid and _owner_is_admin(c)]
    return jsonify({"mine": [{"id": c["id"], "person": c["person"], "status": c["status"]} for c in mine],
                    "examples": [{"id": c["id"], "person": c["person"], "status": c["status"]} for c in examples]})


@app.post("/api/life/corpora")
@login_required
def life_corpus_create():
    person = re.sub(r"\s+", " ", ((request.get_json(silent=True) or {}).get("person") or "")).strip()
    if not 2 <= len(person) <= 120:
        return error("Type the person's name (2 to 120 characters).")
    if len(db.list_corpora(current_user_id())) >= 20:
        return error("You have 20 collections. Delete one first.")
    cid = db.create_corpus(current_user_id(), person)
    return jsonify(corpus_json(db.get_corpus(cid)))


@app.get("/api/life/corpora/<int:corpus_id>")
@login_required
def life_corpus_get(corpus_id):
    return jsonify(corpus_json(_corpus_for(corpus_id)))


@app.delete("/api/life/corpora/<int:corpus_id>")
@login_required
def life_corpus_delete(corpus_id):
    c = _corpus_for(corpus_id, write=True)
    if c["status"] == "adding":
        return error("Pages are still being added. Wait until they're done.", 409)
    db.delete_corpus(corpus_id)
    lifestory._index.pop(corpus_id, None)
    return jsonify({"ok": True})


@app.post("/api/life/corpora/<int:corpus_id>/sources")
@login_required
def life_sources(corpus_id):
    c = _corpus_for(corpus_id, write=True)
    if c["status"] == "adding":
        return error("Pages are still being added. Wait until they're done.", 409)
    files = []
    for f in request.files.getlist("files"):
        if not f or not f.filename:
            continue
        data = f.read()
        if not data:
            continue
        if len(data) > lifestory.MAX_FILE:
            return error(f"{f.filename} is over {lifestory.MAX_FILE // 2**20} MB.")
        files.append((f.filename, data, f.mimetype or ""))
    urls = [u.strip() for u in (request.form.get("urls") or "").split() if u.strip()]
    if not files and not urls:
        return error("Choose files or paste links first.")
    if len(files) + len(urls) > 60:
        return error("Up to 60 documents at a time.")
    ok, _, wait = take_limit(uploads_per_user, current_user_id())
    if not ok:
        return error(f"That's a lot of uploads this hour. Try again in {minutes(wait)}.", 429)
    lifestory.add_sources(corpus_id, current_user_id(), files, urls)
    return jsonify(corpus_json(db.get_corpus(corpus_id)))


@app.delete("/api/life/corpora/<int:corpus_id>/docs/<int:doc_id>")
@login_required
def life_doc_delete(corpus_id, doc_id):
    c = _corpus_for(corpus_id, write=True)
    if c["status"] == "adding":
        return error("Pages are still being added. Wait until they're done.", 409)
    db.delete_doc(corpus_id, doc_id)
    lifestory._index.pop(corpus_id, None)
    c = db.get_corpus(corpus_id)
    if not c["chunks"]:
        db.update_corpus(corpus_id, status="empty", stage="")
    return jsonify(corpus_json(db.get_corpus(corpus_id)))


@app.get("/api/life/corpora/<int:corpus_id>/grep")
@login_required
def life_grep(corpus_id):
    _corpus_for(corpus_id)
    q = (request.args.get("q") or "").strip()
    if len(q) < 3:
        return error("Search for at least 3 characters.")
    return jsonify({"q": q, "hits": lifestory.grep(corpus_id, q)})


@app.post("/api/life/corpora/<int:corpus_id>/stories")
@login_required
def life_story_start(corpus_id):
    _corpus_for(corpus_id)
    canary = ((request.get_json(silent=True) or {}).get("canary") or "").strip()
    ok, _, wait = take_limit(stories_per_user, current_user_id())
    if not ok:
        return error(f"That's the most stories for one hour. Try again in {minutes(wait)}.", 429)
    try:
        sid, slug = lifestory.start_story(corpus_id, current_user_id(), canary)
    except lifestory.Refused as e:
        stories_per_user.refund(current_user_id())
        return error(str(e))
    return jsonify({"slug": slug})


def _life_story(slug):
    s = db.get_life_story(slug=slug)
    if not s:
        abort(404)
    s["result"] = json.loads(s["result"]) if s.get("result") else None
    return s


@app.get("/api/life/stories/<slug>")
def life_story_get(slug):
    s = _life_story(slug)
    out = {k: s[k] for k in ("slug", "person", "status", "stage", "progress", "error", "canary")}
    out["seconds"] = round((s["done_at"] or time.time()) - s["started_at"])
    if s["status"] == "done" and request.args.get("full"):
        out["result"] = s["result"]
    return jsonify(out)


@app.get("/life/s/<slug>")
def life_story_page(slug):
    s = _life_story(slug)
    user = current_user()
    return render_template("life_story.html", s=s, r=s["result"], user=user, admin=is_admin(user),
                           paragraphs=lifestory.paragraphs(s["result"]) if s["result"] else [],
                           balance=billing.money(db.balance(user["id"])) if user else None)


def _log_rows(s):
    rows = db.rag_logs(s["id"])
    for r in rows:
        r["chunk_ids"] = json.loads(r["chunk_ids"] or "[]")
        r["scores"] = json.loads(r["scores"]) if r["scores"] else None
    return rows


@app.get("/life/s/<slug>/log.json")
def life_story_log_json(slug):
    s = _life_story(slug)
    return Response(json.dumps({"story": {k: s[k] for k in ("slug", "person", "canary", "status", "started_at",
                                                             "done_at")},
                                "result": s["result"], "log": _log_rows(s)}, indent=1, default=str),
                    mimetype="application/json",
                    headers={"Content-Disposition": f'inline; filename="life-story-{slug}-log.json"'})


@app.get("/life/s/<slug>/log")
def life_story_log(slug):
    s = _life_story(slug)
    user = current_user()
    return render_template("life_log.html", s=s, r=s["result"], rows=_log_rows(s), user=user, admin=is_admin(user),
                           balance=billing.money(db.balance(user["id"])) if user else None)


@app.get("/life/s/<slug>/story.md")
def life_story_md(slug):
    s = _life_story(slug)
    r = s["result"]
    if not r:
        abort(404)
    return Response(lifestory.story_markdown(r, s), mimetype="text/markdown; charset=utf-8",
                    headers={"Content-Disposition": f'inline; filename="life-story-{slug}.md"'})


@app.errorhandler(413)
def too_big(_):
    return error("That's too large: up to 100 MB in one go. Add the files in smaller batches.", 413)


if __name__ == "__main__":
    app.run(debug=True, port=int(os.environ.get("PORT", 5000)), threaded=True)
