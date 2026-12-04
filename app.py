import csv
import io
import os
import re
import secrets
import sqlite3
import time
import urllib.parse
import urllib.request
from werkzeug.middleware.proxy_fix import ProxyFix
from datetime import datetime, timedelta, timezone

from flask import (Flask, Response, abort, flash, g, redirect, render_template,
                   request, session, url_for)
from jinja2 import DictLoader

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE, "diggingdeep.db"))
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "changeme")
TZ_OFFSET = float(os.environ.get("TZ_OFFSET_HOURS", "1"))  # Nigeria = UTC+1

STATUSES = ["Pending", "Under Review", "Researching", "Answered", "Published", "Archived"]


def _secret():
    s = os.environ.get("SECRET_KEY")
    if s:
        return s
    p = os.path.join(BASE, ".secret_key")
    if os.path.exists(p):
        with open(p) as f:
            return f.read().strip()
    s = secrets.token_hex(32)
    try:
        with open(p, "w") as f:
            f.write(s)
    except OSError:  # read-only host (set SECRET_KEY there)
        pass
    return s


app = Flask(__name__, static_folder="public", static_url_path="")
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
app.secret_key = _secret()
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=bool(os.environ.get("VERCEL") or os.environ.get("RENDER")),
                  MAX_CONTENT_LENGTH=64 * 1024)

# ---------------------------------------------------------------- database
# Neon (Postgres) when DATABASE_URL is set, otherwise a local SQLite file.

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
PG = DATABASE_URL.startswith("postgres")
if PG:
    import psycopg
    from psycopg.rows import dict_row

COLUMNS = """
  body TEXT NOT NULL,
  bible_refs TEXT NOT NULL DEFAULT '',
  name TEXT NOT NULL DEFAULT '',
  anonymous INTEGER NOT NULL DEFAULT 1,
  session_id INTEGER REFERENCES sessions(id),
  status TEXT NOT NULL DEFAULT 'Pending',
  category TEXT NOT NULL DEFAULT '',
  duplicate_of INTEGER,
  seen INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  answer TEXT NOT NULL DEFAULT '',
  answer_refs TEXT NOT NULL DEFAULT '',
  answer_extra TEXT NOT NULL DEFAULT '',
  notes TEXT NOT NULL DEFAULT '',
  published_at TEXT"""


def schema_statements():
    pk = "SERIAL PRIMARY KEY" if PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
    return [
        "CREATE TABLE IF NOT EXISTS sessions(id %s, title TEXT NOT NULL, "
        "is_current INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL)" % pk,
        "CREATE TABLE IF NOT EXISTS questions(id %s,%s)" % (pk, COLUMNS),
        "CREATE INDEX IF NOT EXISTS idx_q_status ON questions(status)",
        "CREATE INDEX IF NOT EXISTS idx_q_created ON questions(created_at)",
    ]


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


class DB:
    def __init__(self):
        if PG:
            self.con = psycopg.connect(DATABASE_URL, row_factory=dict_row, prepare_threshold=None)
        else:
            self.con = sqlite3.connect(DB_PATH)
            self.con.row_factory = sqlite3.Row

    def execute(self, sql, params=()):
        if PG:
            sql = sql.replace("?", "%s").replace(" LIKE ", " ILIKE ")
        return self.con.execute(sql, params)

    def commit(self):
        self.con.commit()

    def close(self):
        self.con.close()


_ready = False


def ensure_ready():
    global _ready
    if _ready:
        return
    d = DB()
    try:
        try:
            for stmt in schema_statements():
                d.execute(stmt)
            d.commit()
        except Exception:  # another instance may be creating the tables at the same moment
            d.con.rollback()
        if not d.execute("SELECT 1 AS x FROM sessions").fetchone():
            d.execute("INSERT INTO sessions(title,is_current,created_at) VALUES('General',1,?)", (now(),))
            d.commit()
        _ready = True
    finally:
        d.close()


def db():
    if "db" not in g:
        g.db = DB()
    return g.db


@app.teardown_appcontext
def close_db(_):
    d = g.pop("db", None)
    if d is not None:
        d.close()


def notify_new_question(body):
    """Send a Telegram message to the coordinator. Never blocks or breaks a submission."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chats = [c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]
    if not token or not chats:
        return
    preview = body if len(body) <= 400 else body[:400] + "..."
    text = "New question for Digging Deep:\n\n" + preview + "\n\nOpen the dashboard: " + url_for("dashboard", _external=True)
    for chat in chats:
        try:
            data = urllib.parse.urlencode({"chat_id": chat, "text": text, "disable_web_page_preview": "true"}).encode()
            urllib.request.urlopen(
                urllib.request.Request("https://api.telegram.org/bot%s/sendMessage" % token, data=data), timeout=5).read()
        except Exception:
            pass


# ---------------------------------------------------------------- helpers

@app.template_filter("local")
def local(v):
    if not v:
        return ""
    d = datetime.strptime(v, "%Y-%m-%dT%H:%M:%S") + timedelta(hours=TZ_OFFSET)
    return d.strftime("%d %b %Y, %H:%M")


def csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_hex(16)
    return session["_csrf"]


@app.context_processor
def inject():
    unseen = 0
    if session.get("admin"):
        unseen = db().execute("SELECT COUNT(*) AS n FROM questions WHERE seen=0").fetchone()["n"]
    return dict(csrf_token=csrf_token, unseen=unseen, year=datetime.now().year, statuses=STATUSES,
                is_admin=bool(session.get("admin")))


@app.context_processor
def asset_versions():
    """Cache-bust static assets by file mtime so edited CSS/JS actually reloads."""
    def ver(filename):
        try:
            return str(int(os.path.getmtime(os.path.join(BASE, "public", filename))))
        except OSError:
            return "0"
    return dict(css_ver=ver("style.css"))


@app.before_request
def guard():
    ensure_ready()
    if request.method == "POST":
        t = session.get("_csrf", "")
        if not t or not secrets.compare_digest(t, request.form.get("_csrf", "")):
            abort(400)
    if request.path.startswith("/admin") and request.endpoint != "login" and not session.get("admin"):
        return redirect(url_for("login", next=request.path))


@app.errorhandler(400)
def bad_request(_):
    return render_template("error.html", title="This page expired",
                           message="Go back, reload the page and try again."), 400


@app.errorhandler(404)
def not_found(_):
    return render_template("error.html", title="Page not found",
                           message="That page does not exist."), 404


def words(t):
    return {w for w in re.findall(r"[a-z']+", t.lower()) if len(w) > 3}


def similar(d, row):
    a = words(row["body"])
    if not a:
        return []
    out = []
    for r in d.execute("SELECT id, body, status FROM questions WHERE id != ?", (row["id"],)):
        b = words(r["body"])
        if not b:
            continue
        j = len(a & b) / len(a | b)
        if j >= 0.35:
            out.append((j, r))
    out.sort(key=lambda x: -x[0])
    return [r for _, r in out[:5]]


def wa_text(q):
    ans = q["answer"].strip()
    if q["answer_extra"].strip():
        ans += "\n\n" + q["answer_extra"].strip()
    parts = [
        "*DIGGING DEEP \u2014 QUESTION & ANSWER*",
        "*Question:* " + q["body"].strip(),
        "*Biblical Answer:* " + ans,
    ]
    if q["answer_refs"].strip():
        parts.append("*Scriptural References:* " + q["answer_refs"].strip())
    return "\n\n".join(parts)


def safe_cell(v):
    v = "" if v is None else str(v)
    return "'" + v if v[:1] in ("=", "+", "-", "@") else v


# ---------------------------------------------------------------- public

@app.route("/", methods=["GET", "POST"])
def submit():
    d = db()
    cur = d.execute("SELECT * FROM sessions WHERE is_current=1").fetchone()
    form = {"body": "", "bible_refs": "", "name": "", "anonymous": "1"}
    error = ""
    if request.method == "POST":
        if request.form.get("website"):  # honeypot: bots fill this in
            return redirect(url_for("thanks"))
        body = request.form.get("body", "").strip()
        refs = request.form.get("bible_refs", "").strip()[:300]
        raw_name = request.form.get("name", "").strip()[:80]
        anon = request.form.get("anonymous") == "1"
        form = {"body": body, "bible_refs": refs, "name": raw_name, "anonymous": "1" if anon else ""}
        if not body:
            error = "Write your question before sending."
        elif len(body) > 2000:
            error = "Your question is longer than 2000 characters. Shorten it a little."
        else:
            name = "" if anon else raw_name
            t = now()
            d.execute(
                "INSERT INTO questions(body,bible_refs,name,anonymous,session_id,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (body, refs, name, 0 if name else 1, cur["id"] if cur else None, t, t))
            d.commit()
            notify_new_question(body)
            return redirect(url_for("thanks"))
    return render_template("submit.html", form=form, error=error, current=cur)


@app.route("/thanks")
def thanks():
    return render_template("thanks.html")


@app.route("/answers")
def archive():
    d = db()
    q = request.args.get("q", "").strip()
    cat = request.args.get("category", "").strip()
    where = ["status IN ('Published','Archived')", "answer != ''"]
    args = []
    if q:
        like = "%" + q + "%"
        where.append("(body LIKE ? OR answer LIKE ? OR answer_extra LIKE ? OR answer_refs LIKE ?)")
        args += [like] * 4
    if cat:
        where.append("category = ?")
        args.append(cat)
    items = d.execute(
        "SELECT id, body, answer, answer_refs, answer_extra, category, published_at FROM questions WHERE "
        + " AND ".join(where) + " ORDER BY COALESCE(published_at, created_at) DESC, id DESC", args).fetchall()
    cats = [r["category"] for r in d.execute(
        "SELECT DISTINCT category FROM questions WHERE category != '' AND answer != '' "
        "AND status IN ('Published','Archived') ORDER BY category")]
    return render_template("archive.html", items=items, cats=cats, f={"q": q, "category": cat})


# ---------------------------------------------------------------- admin

@app.route("/admin/login", methods=["GET", "POST"])
def login():
    error = ""
    if request.method == "POST":
        pw = request.form.get("password", "")
        if secrets.compare_digest(pw.encode(), ADMIN_PASSWORD.encode()):
            session.clear()
            session["admin"] = True
            session["_csrf"] = secrets.token_hex(16)
            nxt = request.args.get("next", "")
            if nxt.startswith("/admin") and not nxt.startswith("//"):
                return redirect(nxt)
            return redirect(url_for("dashboard"))
        time.sleep(1)
        error = "That password is not correct."
    return render_template("login.html", error=error)


@app.route("/admin/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("submit"))


@app.route("/admin")
def dashboard():
    d = db()
    status = request.args.get("status", "")
    sid = request.args.get("session", "")
    cat = request.args.get("category", "")
    q = request.args.get("q", "").strip()
    where, args = [], []
    if status in STATUSES:
        where.append("q.status=?")
        args.append(status)
    else:
        status = ""
    if sid.isdigit():
        where.append("q.session_id=?")
        args.append(int(sid))
    else:
        sid = ""
    if cat:
        where.append("q.category=?")
        args.append(cat)
    if q:
        like = "%" + q + "%"
        where.append("(q.body LIKE ? OR q.bible_refs LIKE ? OR q.answer LIKE ? OR q.category LIKE ?)")
        args += [like] * 4
    sql = ("SELECT q.*, s.title AS session_title FROM questions q LEFT JOIN sessions s ON s.id=q.session_id"
           + (" WHERE " + " AND ".join(where) if where else "")
           + " ORDER BY q.created_at DESC, q.id DESC")
    rows = d.execute(sql, args).fetchall()
    counts = {r["status"]: r["c"] for r in d.execute("SELECT status, COUNT(*) AS c FROM questions GROUP BY status")}
    sess = d.execute("SELECT id, title FROM sessions ORDER BY id DESC").fetchall()
    cats = [r["category"] for r in d.execute("SELECT DISTINCT category FROM questions WHERE category != '' ORDER BY category")]
    return render_template("dashboard.html", rows=rows, counts=counts, total=sum(counts.values()),
                           sess=sess, cats=cats,
                           f={"status": status, "session": sid, "category": cat, "q": q})


@app.route("/admin/q/<int:qid>", methods=["GET", "POST"])
def question(qid):
    d = db()
    row = d.execute("SELECT q.*, s.title AS session_title FROM questions q "
                    "LEFT JOIN sessions s ON s.id=q.session_id WHERE q.id=?", (qid,)).fetchone()
    if not row:
        abort(404)
    if request.method == "POST":
        action = request.form.get("action", "save")
        if action == "delete":
            d.execute("DELETE FROM questions WHERE id=?", (qid,))
            d.commit()
            flash("Question deleted", "ok")
            return redirect(url_for("dashboard"))
        status = request.form.get("status", row["status"])
        if status not in STATUSES:
            status = row["status"]
        answer = request.form.get("answer", "").strip()[:8000]
        answer_refs = request.form.get("answer_refs", "").strip()[:500]
        answer_extra = request.form.get("answer_extra", "").strip()[:8000]
        notes = request.form.get("notes", "").strip()[:8000]
        category = request.form.get("category", "").strip()[:60]
        dup = request.form.get("duplicate_of", "").strip()
        dup = int(dup) if dup.isdigit() and int(dup) != qid else None
        published_at = row["published_at"]
        msg, kind = "Saved", "ok"
        if action in ("answered", "published") and not answer:
            msg, kind = "Write an answer first, then mark it as " + action + ".", "error"
        elif action == "answered":
            status, msg = "Answered", "Marked as answered"
        elif action == "published":
            status, msg = "Published", "Marked as published"
        if status == "Published" and not published_at:
            published_at = now()
        d.execute(
            "UPDATE questions SET status=?, category=?, duplicate_of=?, answer=?, answer_refs=?, "
            "answer_extra=?, notes=?, published_at=?, updated_at=? WHERE id=?",
            (status, category, dup, answer, answer_refs, answer_extra, notes, published_at, now(), qid))
        d.commit()
        flash(msg, kind)
        return redirect(url_for("question", qid=qid))
    if not row["seen"]:
        d.execute("UPDATE questions SET seen=1 WHERE id=?", (qid,))
        d.commit()
    cats = [r["category"] for r in d.execute("SELECT DISTINCT category FROM questions WHERE category != '' ORDER BY category")]
    wa = wa_text(row) if row["answer"].strip() else ""
    wa_url = "https://wa.me/?text=" + urllib.parse.quote(wa) if wa else ""
    return render_template("question.html", r=row, similar=similar(d, row), cats=cats, wa=wa, wa_url=wa_url)


@app.route("/admin/sessions", methods=["GET", "POST"])
def sessions():
    d = db()
    if request.method == "POST":
        action = request.form.get("action")
        if action == "add":
            title = request.form.get("title", "").strip()[:80]
            if not title:
                flash("Give the session a name first.", "error")
            else:
                d.execute("UPDATE sessions SET is_current=0")
                d.execute("INSERT INTO sessions(title,is_current,created_at) VALUES(?,1,?)", (title, now()))
                d.commit()
                flash("Session added and set as current", "ok")
        elif action == "current":
            sid = request.form.get("id", "")
            if sid.isdigit():
                d.execute("UPDATE sessions SET is_current=0")
                d.execute("UPDATE sessions SET is_current=1 WHERE id=?", (int(sid),))
                d.commit()
                flash("Current session changed", "ok")
        return redirect(url_for("sessions"))
    rows = d.execute("SELECT s.*, (SELECT COUNT(*) FROM questions WHERE session_id=s.id) AS n "
                     "FROM sessions s ORDER BY s.id DESC").fetchall()
    return render_template("sessions.html", rows=rows)


@app.route("/admin/export.csv")
def export():
    rows = db().execute("SELECT q.*, s.title AS session_title FROM questions q "
                        "LEFT JOIN sessions s ON s.id=q.session_id ORDER BY q.id").fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "received", "session", "status", "category", "name", "question", "bible_refs",
                "answer", "answer_refs", "more_explanation", "research_notes", "published"])
    for r in rows:
        w.writerow([safe_cell(x) for x in (
            r["id"], r["created_at"], r["session_title"], r["status"], r["category"],
            r["name"] if not r["anonymous"] else "Anonymous", r["body"], r["bible_refs"],
            r["answer"], r["answer_refs"], r["answer_extra"], r["notes"], r["published_at"])])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=digging-deep-questions.csv"})


# ---------------------------------------------------------------- templates

TEMPLATES = {}

TEMPLATES["base.html"] = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#0B0B0D">
<title>{% block title %}Digging Deep{% endblock %}</title>
<link rel="icon" type="image/svg+xml" href="{{ url_for('static', filename='favicon.svg') }}">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Instrument+Serif:ital@0;1&family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap" rel="stylesheet">
<link rel="stylesheet" href="{{ url_for('static', filename='style.css') }}?v={{ css_ver }}">
</head>
<body>
<a class="skip" href="#main">Skip to main content</a>
<canvas class="cosmos" aria-hidden="true"></canvas>
<header class="top">
  <div class="wrap top-in">
    <a class="brandset" href="{{ url_for('submit') }}">
      <span class="logo-pair">
        <span class="logo-frame"><img class="logo" src="{{ url_for('static', filename='rccg.png') }}" alt="RCCG logo" width="38" height="38"></span>
        <span class="logo-frame"><img class="logo" src="{{ url_for('static', filename='r38ta.png') }}" alt="RCCG Region 38 Teens Affairs logo" width="38" height="38"></span>
      </span>
      <span class="brand-text">
        <span class="brand">Region 38 Teens</span>
        <span class="brand-sub">ERDD &middot; Digging Deep</span>
      </span>
    </a>
    <button class="menu-btn" type="button" aria-expanded="false" aria-controls="nav-drawer" aria-label="Toggle navigation menu">
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><line x1="3" y1="7" x2="21" y2="7"/><line x1="3" y1="12" x2="21" y2="12"/><line x1="3" y1="17" x2="21" y2="17"/></svg>
    </button>
    <div class="nav-wrap" id="nav-drawer">
      <nav class="main-nav" aria-label="Main">
        {% if is_admin %}
          <a href="{{ url_for('dashboard') }}" {% if request.endpoint == 'dashboard' %}aria-current="page"{% endif %}>Questions{% if unseen %} <span class="count">{{ unseen }}</span>{% endif %}</a>
          <a href="{{ url_for('sessions') }}" {% if request.endpoint == 'sessions' %}aria-current="page"{% endif %}>Sessions</a>
          <a href="{{ url_for('archive') }}" {% if request.endpoint == 'archive' %}aria-current="page"{% endif %}>Answers</a>
          <form method="post" action="{{ url_for('logout') }}" class="inline">
            <input type="hidden" name="_csrf" value="{{ csrf_token() }}">
            <button class="link" type="submit">Log out</button>
          </form>
        {% else %}
          <a href="{{ url_for('submit') }}" {% if request.endpoint == 'submit' %}aria-current="page"{% endif %}>Ask</a>
          <a href="{{ url_for('archive') }}" {% if request.endpoint == 'archive' %}aria-current="page"{% endif %}>Answers</a>
        {% endif %}
      </nav>
      {% if is_admin %}
        <a class="nav-cta" href="{{ url_for('submit') }}">Public Ask <span class="arr" aria-hidden="true">&#8599;</span></a>
      {% elif request.endpoint == 'submit' %}
        <a class="nav-cta" href="{{ url_for('archive') }}">Answers Library <span class="arr" aria-hidden="true">&#8599;</span></a>
      {% else %}
        <a class="nav-cta" href="{{ url_for('submit') }}">Ask a Question <span class="arr" aria-hidden="true">&#8599;</span></a>
      {% endif %}
    </div>
  </div>
</header>
<main class="wrap" id="main" tabindex="-1">
  {% with msgs = get_flashed_messages(with_categories=true) %}
    {% for kind, m in msgs %}<p class="flash {{ kind }}" role="status">{{ m }}</p>{% endfor %}
  {% endwith %}
  {% block content %}{% endblock %}
</main>
<footer class="wrap foot">
  <div class="foot-in">
    <p>&copy; {{ year }} RCCG Region 38 Teens ERDD. All rights reserved.</p>
    <p class="foot-tagline">Going beyond the surface of God's Word.</p>
  </div>
</footer>
<script>
document.addEventListener('click', function (e) {
  var b = e.target.closest('[data-copy]');
  if (!b) return;
  var el = document.querySelector(b.getAttribute('data-copy'));
  var t = el.value !== undefined ? el.value : el.textContent;
  var label = b.textContent;
  function done() { b.textContent = 'Copied \u2713'; setTimeout(function () { b.textContent = label; }, 1600); }
  function fallback() {
    if (el.select) { el.select(); el.setSelectionRange(0, 99999); }
    try { document.execCommand('copy'); done(); } catch (x) {}
  }
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(t).then(done, fallback);
  } else { fallback(); }
});

(function () {
  var btn = document.querySelector('.menu-btn');
  var drawer = document.getElementById('nav-drawer');
  if (btn && drawer) {
    btn.addEventListener('click', function () {
      var open = drawer.classList.toggle('open');
      btn.setAttribute('aria-expanded', open ? 'true' : 'false');
    });
    document.addEventListener('click', function (e) {
      if (drawer.classList.contains('open') && !e.target.closest('.top')) {
        drawer.classList.remove('open');
        btn.setAttribute('aria-expanded', 'false');
      }
    });
  }
})();

(function () {
  var c = document.querySelector('.cosmos');
  if (!c || !c.getContext) return;
  var ctx = c.getContext('2d');
  var reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  var w = 0, h = 0, pts = [];
  function init() {
    var dpr = Math.min(window.devicePixelRatio || 1, 2);
    w = window.innerWidth;
    h = window.innerHeight;
    c.width = w * dpr;
    c.height = h * dpr;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    var count = Math.min(150, Math.floor((w * h) / 11000));
    pts = [];
    for (var i = 0; i < count; i++) {
      pts.push({
        x: Math.random() * w,
        y: Math.random() * h,
        r: Math.random() < 0.85 ? 1 : 1.6,
        a: 0.12 + Math.random() * 0.45,
        vy: 0.04 + Math.random() * 0.08,
        accent: Math.random() < 0.08
      });
    }
  }
  function render() {
    ctx.clearRect(0, 0, w, h);
    for (var i = 0; i < pts.length; i++) {
      var p = pts[i];
      if (!reduce) {
        p.y -= p.vy;
        if (p.y < -4) { p.y = h + 4; p.x = Math.random() * w; }
      }
      ctx.globalAlpha = p.a;
      ctx.fillStyle = p.accent ? '#FF5D3A' : '#E8E6DF';
      ctx.fillRect(Math.round(p.x), Math.round(p.y), p.r, p.r);
    }
    if (!reduce) requestAnimationFrame(render);
  }
  window.addEventListener('resize', function () { init(); if (reduce) render(); });
  init();
  render();
})();

(function () {
  if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  var lens = document.querySelector('[data-lens]');
  var stage = document.querySelector('.hero-visual');
  if (!lens || !stage) return;
  stage.addEventListener('mousemove', function (e) {
    var r = stage.getBoundingClientRect();
    var dx = ((e.clientX - r.left) / r.width - 0.5) * 22;
    var dy = ((e.clientY - r.top) / r.height - 0.5) * 22;
    lens.style.transform = 'translate3d(' + dx.toFixed(1) + 'px,' + dy.toFixed(1) + 'px,0)';
  });
  stage.addEventListener('mouseleave', function () {
    lens.style.transform = 'translate3d(0,0,0)';
  });
})();
</script>
</body>
</html>"""

TEMPLATES["error.html"] = """{% extends "base.html" %}
{% block title %}{{ title }}{% endblock %}
{% block content %}
<section class="studio-card narrow">
  <p class="eyebrow"><span class="eyebrow-dot" aria-hidden="true"></span>Notice</p>
  <h1>{{ title }}</h1>
  <p class="lead">{{ message }}</p>
  <div class="btns">
    <a class="btn primary" href="{{ url_for('submit') }}">Go to the question page <span class="arr" aria-hidden="true">&#8599;</span></a>
  </div>
</section>
{% endblock %}"""

TEMPLATES["submit.html"] = """{% extends "base.html" %}
{% block title %}Ask a question | Digging Deep{% endblock %}
{% block content %}
<section class="hero">
  <div class="hero-copy">
    <p class="eyebrow"><span class="eyebrow-dot" aria-hidden="true"></span>RCCG Region 38 Teens &middot; Digging Deep</p>
    <h1 class="hero-title">Got a question<span class="serif-italic">about God's Word?</span></h1>
    <p class="lead">Send it here instead of the WhatsApp group. It goes privately to the coordinator, who researches it against Scripture and shares the answer with everyone.</p>
    {% if current %}<p class="session-pill">Current session: <strong>{{ current.title }}</strong></p>{% endif %}
    <div class="hero-actions">
      <a class="btn primary" href="#ask-form">Ask a question <span class="arr" aria-hidden="true">&#8599;</span></a>
      <a class="btn light" href="{{ url_for('archive') }}">Browse answers <span class="arr" aria-hidden="true">&#8599;</span></a>
    </div>
    <a class="hero-sublink" href="#how-it-works"><span>How Digging Deep works</span><span class="play-badge" aria-hidden="true">&#9656;</span></a>
  </div>
  <div class="hero-visual" aria-hidden="true">
    <div class="lens-stage">
      <svg class="strata-svg" viewBox="0 0 400 400" fill="none" xmlns="http://www.w3.org/2000/svg">
        <defs>
          <radialGradient id="strataGlow" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stop-color="#FF5D3A" stop-opacity="0.22"/>
            <stop offset="65%" stop-color="#E2A84B" stop-opacity="0.06"/>
            <stop offset="100%" stop-color="#0B0B0D" stop-opacity="0"/>
          </radialGradient>
        </defs>
        <circle cx="200" cy="200" r="185" fill="url(#strataGlow)"/>
        <circle cx="200" cy="200" r="176" stroke="rgba(255,255,255,0.08)" stroke-dasharray="2 6"/>
        <circle cx="200" cy="200" r="144" stroke="rgba(255,255,255,0.12)" stroke-dasharray="1 5"/>
        <circle cx="200" cy="200" r="112" stroke="rgba(255,93,58,0.28)" stroke-dasharray="3 5"/>
        <circle cx="200" cy="200" r="78" stroke="rgba(255,255,255,0.16)"/>
        <line x1="200" y1="12" x2="200" y2="388" stroke="rgba(255,255,255,0.07)"/>
        <line x1="12" y1="200" x2="388" y2="200" stroke="rgba(255,255,255,0.07)"/>
        <path d="M56 146C106 122 152 114 200 114C248 114 294 122 344 146" stroke="rgba(245,244,240,0.22)" stroke-dasharray="2 4"/>
        <path d="M40 200C98 180 148 172 200 172C252 172 302 180 360 200" stroke="rgba(255,93,58,0.35)" stroke-dasharray="2 4"/>
        <path d="M56 254C106 278 152 286 200 286C248 286 294 278 344 254" stroke="rgba(245,244,240,0.22)" stroke-dasharray="2 4"/>
        <circle cx="200" cy="24" r="3" fill="#FF5D3A"/>
        <circle cx="376" cy="200" r="2.5" fill="#E2A84B"/>
        <circle cx="200" cy="376" r="2.5" fill="#F5F4F0" fill-opacity="0.5"/>
        <circle cx="24" cy="200" r="2.5" fill="#F5F4F0" fill-opacity="0.5"/>
      </svg>
      <div class="lens-reticle" data-lens>
        <div class="lens-inner">
          <span class="lens-kicker">Beyond the surface</span>
          <span class="lens-title">Digging Deep</span>
          <span class="lens-ref">2 Timothy 2:15</span>
        </div>
      </div>
    </div>
  </div>
</section>

<section id="how-it-works" class="arch-section" aria-label="How Digging Deep works">
  <div class="arch-head">
    <span class="arch-label">How it works</span>
    <span class="arch-caption">Honest questions, careful Scripture study, shared clarity.</span>
  </div>
  <div class="arch-grid">
    <div class="arch-cell">
      <span class="arch-num">01</span>
      <h3>Ask freely or anonymously</h3>
      <p>Submit any question from Bible study without feeling shy in the WhatsApp chat. Your name stays private if you prefer.</p>
    </div>
    <div class="arch-cell">
      <span class="arch-num">02</span>
      <h3>Researched in Scripture</h3>
      <p>The coordinator receives your question, studies it carefully against the Bible, and prepares a clear response.</p>
    </div>
    <div class="arch-cell">
      <span class="arch-num">03</span>
      <h3>Shared &amp; preserved</h3>
      <p>Answers are posted to the teens WhatsApp group and added to the searchable answers library for everyone.</p>
    </div>
  </div>
</section>

<section id="ask-form" class="studio-card narrow">
  <div class="card-top">
    <div>
      <p class="eyebrow"><span class="eyebrow-dot" aria-hidden="true"></span>Submit a question</p>
      <h2 style="margin:0;">Write your <span class="serif-italic">question</span></h2>
    </div>
    <span class="card-index" aria-hidden="true">01</span>
  </div>
  {% if error %}<p class="flash error" role="alert">{{ error }}</p>{% endif %}
  <form method="post" class="stack" autocomplete="off">
    <input type="hidden" name="_csrf" value="{{ csrf_token() }}">
    <div class="hp" aria-hidden="true"><label>Website <input type="text" name="website" tabindex="-1" autocomplete="off"></label></div>
    <label for="body">Your question <span class="opt" id="body-count">0 / 2000</span></label>
    <textarea id="body" name="body" rows="6" maxlength="2000" required placeholder="Write it however it comes to you. Long questions are fine.">{{ form.body }}</textarea>
    <label for="refs">Bible references <span class="opt">optional</span></label>
    <input id="refs" name="bible_refs" maxlength="300" value="{{ form.bible_refs }}" placeholder="For example: Romans 8:1, John 3:16">
    <label class="check"><input type="checkbox" id="anon" name="anonymous" value="1" {% if form.anonymous %}checked{% endif %}> Ask anonymously</label>
    <div id="namebox">
      <label for="name">Your name <span class="opt">optional</span></label>
      <input id="name" name="name" maxlength="80" value="{{ form.name }}" placeholder="Enter your name">
      <p class="hint">Only the coordinator sees your name. It is never posted in the group.</p>
    </div>
    <button class="btn primary" type="submit">Send question <span class="arr" aria-hidden="true">&#8599;</span></button>
  </form>
</section>
<script>
(function () {
  var a = document.getElementById('anon'), b = document.getElementById('namebox');
  function s() { b.hidden = a.checked; }
  a.addEventListener('change', s); s();

  var body = document.getElementById('body'), cnt = document.getElementById('body-count');
  if (body && cnt) {
    function upd() { cnt.textContent = body.value.length + ' / 2000'; }
    body.addEventListener('input', upd); upd();
  }

  var cta = document.querySelector('a[href="#ask-form"]');
  if (cta && body) {
    cta.addEventListener('click', function () {
      setTimeout(function () { body.focus({ preventScroll: true }); }, 350);
    });
  }
})();
</script>
{% endblock %}"""

TEMPLATES["thanks.html"] = """{% extends "base.html" %}
{% block title %}Question received | Digging Deep{% endblock %}
{% block content %}
<section class="studio-card narrow" style="margin-top:var(--s-7);">
  <div class="card-top">
    <div>
      <p class="eyebrow"><span class="eyebrow-dot" aria-hidden="true"></span>Submission confirmed</p>
      <h1 style="margin:0;">Question <span class="serif-italic">received.</span></h1>
    </div>
    <span class="card-index" aria-hidden="true">&#10003;</span>
  </div>
  <p class="lead">The coordinator has received your question and will research it against Scripture. Once answered, you will see it in the WhatsApp group and in the answers library.</p>
  <div class="btns">
    <a class="btn primary" href="{{ url_for('submit') }}">Ask another question <span class="arr" aria-hidden="true">&#8599;</span></a>
    <a class="btn light" href="{{ url_for('archive') }}">Browse answers <span class="arr" aria-hidden="true">&#8599;</span></a>
  </div>
</section>
{% endblock %}"""

TEMPLATES["archive.html"] = """{% extends "base.html" %}
{% block title %}Answers | Digging Deep{% endblock %}
{% block content %}
<div class="page-head">
  <div>
    <p class="eyebrow"><span class="eyebrow-dot" aria-hidden="true"></span>Scriptural Archive</p>
    <h1>Answers <span class="serif-italic">Library</span></h1>
    <p class="lead">Questions researched and answered from Digging Deep Bible study sessions.</p>
  </div>
  <span class="session-pill"><strong>{{ items|length }}</strong> answered question{{ '' if items|length == 1 else 's' }}</span>
</div>

<form method="get" class="filters">
  <input type="search" name="q" value="{{ f.q }}" placeholder="Search questions, answers, or Scripture" aria-label="Search">
  {% if cats %}
  <select name="category" aria-label="Topic">
    <option value="">All topics</option>
    {% for c in cats %}<option value="{{ c }}" {% if c == f.category %}selected{% endif %}>{{ c }}</option>{% endfor %}
  </select>
  {% endif %}
  <button class="btn primary" type="submit">Search <span class="arr" aria-hidden="true">&#8599;</span></button>
</form>

{% if not items %}
  <p class="empty">{% if f.q or f.category %}Nothing matches that search. Try fewer words or pick all topics.{% else %}No answers yet. Published answers will appear here.{% endif %}</p>
{% else %}
<div class="qa-list">
{% for r in items %}
<details class="qa">
  <summary>
    <span class="qa-q-top">
      <span class="qa-num">{{ '%02d' % loop.index }}</span>
      {% if r.category %}<span class="tag">{{ r.category }}</span>{% endif %}
    </span>
    <span>{{ r.body }}</span>
  </summary>
  <div class="answer">
    <p class="pre">{{ r.answer }}</p>
    {% if r.answer_extra %}<p class="pre">{{ r.answer_extra }}</p>{% endif %}
    {% if r.answer_refs %}<p class="refs"><strong>Scripture:</strong> {{ r.answer_refs }}</p>{% endif %}
  </div>
</details>
{% endfor %}
</div>
{% endif %}
{% endblock %}"""

TEMPLATES["login.html"] = """{% extends "base.html" %}
{% block title %}Log in | Digging Deep{% endblock %}
{% block content %}
<section class="studio-card narrow" style="margin-top:var(--s-7);">
  <div class="card-top">
    <div>
      <p class="eyebrow"><span class="eyebrow-dot" aria-hidden="true"></span>Coordinator Access</p>
      <h1 style="margin:0;font-size:clamp(1.85rem,4vw,2.5rem);">Coordinator <span class="serif-italic">sign in</span></h1>
    </div>
    <span class="card-index" aria-hidden="true">00</span>
  </div>
  {% if error %}<p class="flash error" role="alert">{{ error }}</p>{% endif %}
  <form method="post" class="stack">
    <input type="hidden" name="_csrf" value="{{ csrf_token() }}">
    <label for="pw">Password</label>
    <input id="pw" type="password" name="password" required autofocus autocomplete="current-password" placeholder="Enter coordinator password">
    <button class="btn primary" type="submit">Log in <span class="arr" aria-hidden="true">&#8599;</span></button>
  </form>
</section>
{% endblock %}"""

TEMPLATES["dashboard.html"] = """{% extends "base.html" %}
{% block title %}Questions | Digging Deep{% endblock %}
{% block content %}
<div class="page-head">
  <div>
    <p class="eyebrow"><span class="eyebrow-dot" aria-hidden="true"></span>Coordinator Workspace</p>
    <h1>Questions <span class="serif-italic">Queue</span></h1>
  </div>
  <a class="btn" href="{{ url_for('export') }}">Export CSV <span class="arr" aria-hidden="true">&#8599;</span></a>
</div>

<div class="sharebox">
  <label for="link">Submission link to share after Bible study</label>
  <div class="copyrow">
    <input id="link" readonly value="{{ request.host_url }}">
    <button class="btn light" type="button" data-copy="#link">Copy link</button>
  </div>
</div>

<nav class="tabs" aria-label="Filter by status">
  <a href="{{ url_for('dashboard', q=f.q or None, session=f.session or None, category=f.category or None) }}" class="{{ 'on' if not f.status }}">All <span>{{ total }}</span></a>
  {% for s in statuses %}
  <a href="{{ url_for('dashboard', status=s, q=f.q or None, session=f.session or None, category=f.category or None) }}" class="{{ 'on' if f.status == s }}">{{ s }} <span>{{ counts.get(s, 0) }}</span></a>
  {% endfor %}
</nav>

<form method="get" class="filters">
  {% if f.status %}<input type="hidden" name="status" value="{{ f.status }}">{% endif %}
  <input type="search" name="q" value="{{ f.q }}" placeholder="Search questions" aria-label="Search">
  <select name="session" aria-label="Session">
    <option value="">All sessions</option>
    {% for s in sess %}<option value="{{ s.id }}" {% if f.session == s.id|string %}selected{% endif %}>{{ s.title }}</option>{% endfor %}
  </select>
  <select name="category" aria-label="Topic">
    <option value="">All topics</option>
    {% for c in cats %}<option value="{{ c }}" {% if c == f.category %}selected{% endif %}>{{ c }}</option>{% endfor %}
  </select>
  <button class="btn primary" type="submit">Filter</button>
</form>

{% if rows %}
<ul class="list">
  {% for r in rows %}
  <li><a class="row" href="{{ url_for('question', qid=r.id) }}">
    <span class="r-top">
      <span class="st st-{{ r.status|replace(' ', '-')|lower }}">{{ r.status }}</span>
      {% if not r.seen %}<span class="new">New</span>{% endif %}
    </span>
    <span class="r-body">{{ r.body|truncate(160) }}</span>
    <span class="r-meta">
      <span>{{ r.name if (r.name and not r.anonymous) else 'Anonymous' }}</span>
      <span>{{ r.session_title or 'No session' }}</span>
      {% if r.category %}<span>{{ r.category }}</span>{% endif %}
      <span>{{ r.created_at|local }}</span>
    </span>
  </a></li>
  {% endfor %}
</ul>
{% else %}
<p class="empty">{% if total %}No questions match these filters.{% else %}No questions yet. Share the submission link above with the group after Bible study.{% endif %}</p>
{% endif %}
{% endblock %}"""

TEMPLATES["question.html"] = """{% extends "base.html" %}
{% block title %}Question {{ r.id }} | Digging Deep{% endblock %}
{% block content %}
<p><a class="back" href="{{ url_for('dashboard') }}">&larr; Back to questions</a></p>
<article class="card">
  <p style="margin:0;"><span class="st st-{{ r.status|replace(' ', '-')|lower }}">{{ r.status }}</span></p>
  <h1 class="q pre">{{ r.body }}</h1>
  <div class="facts">
    <div><span class="k">Question number</span> {{ r.id }}</div>
    <div><span class="k">From</span> {{ r.name if (r.name and not r.anonymous) else 'Anonymous' }}</div>
    <div><span class="k">Received</span> {{ r.created_at|local }}</div>
    <div><span class="k">Session</span> {{ r.session_title or 'None' }}</div>
    {% if r.bible_refs %}<div><span class="k">Asker's references</span> {{ r.bible_refs }}</div>{% endif %}
    {% if r.published_at %}<div><span class="k">Published</span> {{ r.published_at|local }}</div>{% endif %}
  </div>
</article>
{% if similar %}
<section class="notice">
  <h2>Similar questions</h2>
  <ul>
    {% for s in similar %}
    <li><a href="{{ url_for('question', qid=s.id) }}">{{ s.body|truncate(110) }}</a> <span class="st st-{{ s.status|replace(' ', '-')|lower }}">{{ s.status }}</span> <span class="hint">#{{ s.id }}</span></li>
    {% endfor %}
  </ul>
</section>
{% endif %}
<form method="post" class="stack studio-card editor">
  <div class="card-top">
    <div>
      <p class="eyebrow"><span class="eyebrow-dot" aria-hidden="true"></span>Research &amp; Response</p>
      <h2 style="margin:0;">Prepare <span class="serif-italic">biblical answer</span></h2>
    </div>
    <span class="card-index" aria-hidden="true">#{{ r.id }}</span>
  </div>
  <input type="hidden" name="_csrf" value="{{ csrf_token() }}">
  <div class="fields">
    <div>
      <label for="status">Status</label>
      <select id="status" name="status">
        {% for s in statuses %}<option {% if s == r.status %}selected{% endif %}>{{ s }}</option>{% endfor %}
      </select>
    </div>
    <div>
      <label for="category">Topic</label>
      <input id="category" name="category" maxlength="60" list="cats" value="{{ r.category }}" placeholder="For example: Salvation">
      <datalist id="cats">{% for c in cats %}<option value="{{ c }}">{% endfor %}</datalist>
    </div>
    <div>
      <label for="dup">Same as question # <span class="opt">optional</span></label>
      <input id="dup" name="duplicate_of" type="number" min="1" inputmode="numeric" value="{{ r.duplicate_of or '' }}">
    </div>
  </div>
  <label for="answer">Answer</label>
  <textarea id="answer" name="answer" rows="10">{{ r.answer }}</textarea>
  <p class="hint">Check every answer against Scripture before you publish it.</p>
  <label for="arefs">Scripture references</label>
  <input id="arefs" name="answer_refs" maxlength="500" value="{{ r.answer_refs }}" placeholder="For example: John 3:16; Romans 5:8">
  <label for="extra">More explanation <span class="opt">optional</span></label>
  <textarea id="extra" name="answer_extra" rows="5">{{ r.answer_extra }}</textarea>
  <label for="notes">Research notes <span class="opt">private</span></label>
  <textarea id="notes" name="notes" rows="5" class="notes">{{ r.notes }}</textarea>
  <p class="hint">Research notes are private. They are never published or shown in the answers library.</p>
  <div class="btns">
    <button class="btn primary" type="submit" name="action" value="save">Save changes</button>
    <button class="btn" type="submit" name="action" value="answered">Mark as answered</button>
    <button class="btn light" type="submit" name="action" value="published">Mark as published <span class="arr" aria-hidden="true">&#8599;</span></button>
  </div>
  <p class="hint">Every button saves your changes first.</p>
</form>
<section class="card wa">
  <div class="card-top">
    <div>
      <p class="eyebrow"><span class="eyebrow-dot" aria-hidden="true"></span>Group Broadcast</p>
      <h2 style="margin:0;">WhatsApp <span class="serif-italic">message</span></h2>
    </div>
  </div>
  {% if wa %}
  <textarea id="wa" readonly rows="12">{{ wa }}</textarea>
  <div class="btns">
    <button type="button" class="btn primary" data-copy="#wa">Copy message</button>
    <a class="btn light" href="{{ wa_url }}" target="_blank" rel="noopener">Open in WhatsApp <span class="arr" aria-hidden="true">&#8599;</span></a>
  </div>
  <p class="hint">Built from the last saved version. The asker's name is never included.</p>
  {% else %}
  <p class="hint">Save an answer and the message will appear here, ready to copy.</p>
  {% endif %}
</section>
<form method="post" class="delete" onsubmit="return confirm('Delete this question permanently?');">
  <input type="hidden" name="_csrf" value="{{ csrf_token() }}">
  <button class="btn danger" type="submit" name="action" value="delete">Delete question</button>
</form>
{% endblock %}"""

TEMPLATES["sessions.html"] = """{% extends "base.html" %}
{% block title %}Sessions | Digging Deep{% endblock %}
{% block content %}
<div class="page-head">
  <div>
    <p class="eyebrow"><span class="eyebrow-dot" aria-hidden="true"></span>Study Series</p>
    <h1>Study <span class="serif-italic">Sessions</span></h1>
    <p class="lead">New questions are filed under the current session. Add one each week.</p>
  </div>
</div>

<form method="post" class="stack studio-card">
  <input type="hidden" name="_csrf" value="{{ csrf_token() }}">
  <input type="hidden" name="action" value="add">
  <label for="title" style="margin-top:0;">New session name</label>
  <input id="title" name="title" maxlength="80" required placeholder="For example: Week 14, Prayer">
  <button class="btn primary" type="submit">Add session &amp; make current <span class="arr" aria-hidden="true">&#8599;</span></button>
</form>

<ul class="list sess">
  {% for s in rows %}
  <li class="row">
    <span class="r-body">{{ s.title }}{% if s.is_current %} <span class="new">Current</span>{% endif %}</span>
    <span class="r-meta"><span>{{ s.n }} question{{ '' if s.n == 1 else 's' }}</span><span>{{ s.created_at|local }}</span></span>
    {% if not s.is_current %}
    <form method="post" class="inline">
      <input type="hidden" name="_csrf" value="{{ csrf_token() }}">
      <input type="hidden" name="action" value="current">
      <input type="hidden" name="id" value="{{ s.id }}">
      <button class="link" type="submit">Make current</button>
    </form>
    {% endif %}
  </li>
  {% endfor %}
</ul>
{% endblock %}"""

app.jinja_env.loader = DictLoader(TEMPLATES)

if __name__ == "__main__":
    ensure_ready()
    if ADMIN_PASSWORD == "changeme":
        print("\n  WARNING: using the default admin password 'changeme'."
              "\n  Set your own:  ADMIN_PASSWORD='your-password' python app.py\n")
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
