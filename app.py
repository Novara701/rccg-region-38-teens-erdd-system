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
<meta name="theme-color" content="#14213D">
<title>{% block title %}Digging Deep{% endblock %}</title>
<link rel="icon" type="image/svg+xml" href="{{ url_for('static', filename='favicon.svg') }}">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Fraunces:opsz,wght@9..144,600;9..144,700&display=swap" rel="stylesheet">
<link rel="stylesheet" href="{{ url_for('static', filename='style.css') }}?v={{ css_ver }}">
</head>
<body>
<div class="glory" aria-hidden="true"></div>
<div class="sparks" aria-hidden="true"></div>
<div class="bible" aria-hidden="true"><div class="book3d"><div class="cover"></div><div class="blk bl"><span class="pg"><p><b>John 3:16</b> For God so loved the world, that he gave his only begotten Son, that whosoever believeth in him should not perish, but have everlasting life.</p><p><b>John 1:1</b> In the beginning was the Word, and the Word was with God, and the Word was God.</p><p><b>Psalm 119:105</b> Thy word is a lamp unto my feet, and a light unto my path.</p></span><span class="eb"></span></div><div class="blk br"><span class="pg"><p><b>Genesis 1:1</b> In the beginning God created the heaven and the earth.</p><p><b>Romans 8:28</b> And we know that all things work together for good to them that love God, to them who are the called according to his purpose.</p><p><b>Ecclesiastes 12:1</b> Remember now thy Creator in the days of thy youth.</p></span><span class="eb"></span><span class="es"></span></div><div class="leaf l0"><span class="face "><p><b>Genesis 1:1</b> In the beginning God created the heaven and the earth.</p><p><b>Psalm 23:1</b> The LORD is my shepherd; I shall not want.</p><p><b>Psalm 23:2</b> He maketh me to lie down in green pastures: he leadeth me beside the still waters.</p></span><span class="face back"><p><b>John 1:1</b> In the beginning was the Word, and the Word was with God, and the Word was God.</p><p><b>John 1:14</b> And the Word was made flesh, and dwelt among us.</p><p><b>John 2:5</b> His mother saith unto the servants, Whatsoever he saith unto you, do it.</p></span></div><div class="leaf l1"><span class="face "><p><b>John 3:16</b> For God so loved the world, that he gave his only begotten Son, that whosoever believeth in him should not perish, but have everlasting life.</p><p><b>Luke 1:37</b> For with God nothing shall be impossible.</p><p><b>Luke 2:11</b> For unto you is born this day in the city of David a Saviour, which is Christ the Lord.</p></span><span class="face back"><p><b>Psalm 119:105</b> Thy word is a lamp unto my feet, and a light unto my path.</p><p><b>Psalm 119:11</b> Thy word have I hid in mine heart, that I might not sin against thee.</p><p><b>Proverbs 3:5</b> Trust in the LORD with all thine heart; and lean not unto thine own understanding.</p></span></div><div class="leaf l2"><span class="face "><p><b>Romans 8:28</b> And we know that all things work together for good to them that love God, to them who are the called according to his purpose.</p><p><b>Matthew 6:33</b> But seek ye first the kingdom of God, and his righteousness; and all these things shall be added unto you.</p><p><b>Philippians 4:13</b> I can do all things through Christ which strengtheneth me.</p></span><span class="face back"><p><b>1 Timothy 4:12</b> Let no man despise thy youth; but be thou an example of the believers, in word, in conversation, in charity, in spirit, in faith, in purity.</p><p><b>2 Timothy 2:15</b> Study to shew thyself approved unto God, a workman that needeth not to be ashamed, rightly dividing the word of truth.</p><p><b>Ecclesiastes 12:1</b> Remember now thy Creator in the days of thy youth.</p></span></div><div class="leaf l3"><span class="face "><p><b>Isaiah 41:10</b> Fear thou not; for I am with thee: be not dismayed; for I am thy God: I will strengthen thee.</p><p><b>Psalm 1:2</b> But his delight is in the law of the LORD; and in his law doth he meditate day and night.</p><p><b>Genesis 1:1</b> In the beginning God created the heaven and the earth.</p></span><span class="face back"><p><b>Psalm 23:1</b> The LORD is my shepherd; I shall not want.</p><p><b>Psalm 23:2</b> He maketh me to lie down in green pastures: he leadeth me beside the still waters.</p><p><b>John 1:1</b> In the beginning was the Word, and the Word was with God, and the Word was God.</p></span></div><div class="leaf l4"><span class="face "><p><b>John 1:14</b> And the Word was made flesh, and dwelt among us.</p><p><b>John 2:5</b> His mother saith unto the servants, Whatsoever he saith unto you, do it.</p><p><b>John 3:16</b> For God so loved the world, that he gave his only begotten Son, that whosoever believeth in him should not perish, but have everlasting life.</p></span><span class="face back"><p><b>Luke 1:37</b> For with God nothing shall be impossible.</p><p><b>Luke 2:11</b> For unto you is born this day in the city of David a Saviour, which is Christ the Lord.</p><p><b>Psalm 119:105</b> Thy word is a lamp unto my feet, and a light unto my path.</p></span></div><div class="leaf l5"><span class="face "><p><b>Psalm 119:11</b> Thy word have I hid in mine heart, that I might not sin against thee.</p><p><b>Proverbs 3:5</b> Trust in the LORD with all thine heart; and lean not unto thine own understanding.</p><p><b>Romans 8:28</b> And we know that all things work together for good to them that love God, to them who are the called according to his purpose.</p></span><span class="face back"><p><b>Matthew 6:33</b> But seek ye first the kingdom of God, and his righteousness; and all these things shall be added unto you.</p><p><b>Philippians 4:13</b> I can do all things through Christ which strengtheneth me.</p><p><b>1 Timothy 4:12</b> Let no man despise thy youth; but be thou an example of the believers, in word, in conversation, in charity, in spirit, in faith, in purity.</p></span></div><div class="leaf l6"><span class="face "><p><b>2 Timothy 2:15</b> Study to shew thyself approved unto God, a workman that needeth not to be ashamed, rightly dividing the word of truth.</p><p><b>Ecclesiastes 12:1</b> Remember now thy Creator in the days of thy youth.</p><p><b>Isaiah 41:10</b> Fear thou not; for I am with thee: be not dismayed; for I am thy God: I will strengthen thee.</p></span><span class="face back"><p><b>Psalm 1:2</b> But his delight is in the law of the LORD; and in his law doth he meditate day and night.</p><p><b>Genesis 1:1</b> In the beginning God created the heaven and the earth.</p><p><b>Psalm 23:1</b> The LORD is my shepherd; I shall not want.</p></span></div><div class="leaf l7"><span class="face "><p><b>Psalm 23:2</b> He maketh me to lie down in green pastures: he leadeth me beside the still waters.</p><p><b>John 1:1</b> In the beginning was the Word, and the Word was with God, and the Word was God.</p><p><b>John 1:14</b> And the Word was made flesh, and dwelt among us.</p></span><span class="face back"><p><b>John 2:5</b> His mother saith unto the servants, Whatsoever he saith unto you, do it.</p><p><b>John 3:16</b> For God so loved the world, that he gave his only begotten Son, that whosoever believeth in him should not perish, but have everlasting life.</p><p><b>Luke 1:37</b> For with God nothing shall be impossible.</p></span></div><div class="leaf l8"><span class="face "><p><b>Luke 2:11</b> For unto you is born this day in the city of David a Saviour, which is Christ the Lord.</p><p><b>Psalm 119:105</b> Thy word is a lamp unto my feet, and a light unto my path.</p><p><b>Psalm 119:11</b> Thy word have I hid in mine heart, that I might not sin against thee.</p></span><span class="face back"><p><b>Proverbs 3:5</b> Trust in the LORD with all thine heart; and lean not unto thine own understanding.</p><p><b>Romans 8:28</b> And we know that all things work together for good to them that love God, to them who are the called according to his purpose.</p><p><b>Matthew 6:33</b> But seek ye first the kingdom of God, and his righteousness; and all these things shall be added unto you.</p></span></div><div class="leaf l9"><span class="face "><p><b>Philippians 4:13</b> I can do all things through Christ which strengtheneth me.</p><p><b>1 Timothy 4:12</b> Let no man despise thy youth; but be thou an example of the believers, in word, in conversation, in charity, in spirit, in faith, in purity.</p><p><b>2 Timothy 2:15</b> Study to shew thyself approved unto God, a workman that needeth not to be ashamed, rightly dividing the word of truth.</p></span><span class="face back"><p><b>Ecclesiastes 12:1</b> Remember now thy Creator in the days of thy youth.</p><p><b>Isaiah 41:10</b> Fear thou not; for I am with thee: be not dismayed; for I am thy God: I will strengthen thee.</p><p><b>Psalm 1:2</b> But his delight is in the law of the LORD; and in his law doth he meditate day and night.</p></span></div><div class="leaf l10"><span class="face "><p><b>Genesis 1:1</b> In the beginning God created the heaven and the earth.</p><p><b>Psalm 23:1</b> The LORD is my shepherd; I shall not want.</p><p><b>Psalm 23:2</b> He maketh me to lie down in green pastures: he leadeth me beside the still waters.</p></span><span class="face back"><p><b>John 1:1</b> In the beginning was the Word, and the Word was with God, and the Word was God.</p><p><b>John 1:14</b> And the Word was made flesh, and dwelt among us.</p><p><b>John 2:5</b> His mother saith unto the servants, Whatsoever he saith unto you, do it.</p></span></div><div class="leaf l11"><span class="face "><p><b>John 3:16</b> For God so loved the world, that he gave his only begotten Son, that whosoever believeth in him should not perish, but have everlasting life.</p><p><b>Luke 1:37</b> For with God nothing shall be impossible.</p><p><b>Luke 2:11</b> For unto you is born this day in the city of David a Saviour, which is Christ the Lord.</p></span><span class="face back"><p><b>Psalm 119:105</b> Thy word is a lamp unto my feet, and a light unto my path.</p><p><b>Psalm 119:11</b> Thy word have I hid in mine heart, that I might not sin against thee.</p><p><b>Proverbs 3:5</b> Trust in the LORD with all thine heart; and lean not unto thine own understanding.</p></span></div><div class="leaf l12"><span class="face "><p><b>Romans 8:28</b> And we know that all things work together for good to them that love God, to them who are the called according to his purpose.</p><p><b>Matthew 6:33</b> But seek ye first the kingdom of God, and his righteousness; and all these things shall be added unto you.</p><p><b>Philippians 4:13</b> I can do all things through Christ which strengtheneth me.</p></span><span class="face back"><p><b>1 Timothy 4:12</b> Let no man despise thy youth; but be thou an example of the believers, in word, in conversation, in charity, in spirit, in faith, in purity.</p><p><b>2 Timothy 2:15</b> Study to shew thyself approved unto God, a workman that needeth not to be ashamed, rightly dividing the word of truth.</p><p><b>Ecclesiastes 12:1</b> Remember now thy Creator in the days of thy youth.</p></span></div><div class="leaf l13"><span class="face "><p><b>Isaiah 41:10</b> Fear thou not; for I am with thee: be not dismayed; for I am thy God: I will strengthen thee.</p><p><b>Psalm 1:2</b> But his delight is in the law of the LORD; and in his law doth he meditate day and night.</p><p><b>Genesis 1:1</b> In the beginning God created the heaven and the earth.</p></span><span class="face back"><p><b>Psalm 23:1</b> The LORD is my shepherd; I shall not want.</p><p><b>Psalm 23:2</b> He maketh me to lie down in green pastures: he leadeth me beside the still waters.</p><p><b>John 1:1</b> In the beginning was the Word, and the Word was with God, and the Word was God.</p></span></div><div class="leaf l14"><span class="face "><p><b>John 1:14</b> And the Word was made flesh, and dwelt among us.</p><p><b>John 2:5</b> His mother saith unto the servants, Whatsoever he saith unto you, do it.</p><p><b>John 3:16</b> For God so loved the world, that he gave his only begotten Son, that whosoever believeth in him should not perish, but have everlasting life.</p></span><span class="face back"><p><b>Luke 1:37</b> For with God nothing shall be impossible.</p><p><b>Luke 2:11</b> For unto you is born this day in the city of David a Saviour, which is Christ the Lord.</p><p><b>Psalm 119:105</b> Thy word is a lamp unto my feet, and a light unto my path.</p></span></div><div class="leaf l15"><span class="face "><p><b>Psalm 119:11</b> Thy word have I hid in mine heart, that I might not sin against thee.</p><p><b>Proverbs 3:5</b> Trust in the LORD with all thine heart; and lean not unto thine own understanding.</p><p><b>Romans 8:28</b> And we know that all things work together for good to them that love God, to them who are the called according to his purpose.</p></span><span class="face back"><p><b>Matthew 6:33</b> But seek ye first the kingdom of God, and his righteousness; and all these things shall be added unto you.</p><p><b>Philippians 4:13</b> I can do all things through Christ which strengtheneth me.</p><p><b>1 Timothy 4:12</b> Let no man despise thy youth; but be thou an example of the believers, in word, in conversation, in charity, in spirit, in faith, in purity.</p></span></div><div class="leaf l16"><span class="face "><p><b>2 Timothy 2:15</b> Study to shew thyself approved unto God, a workman that needeth not to be ashamed, rightly dividing the word of truth.</p><p><b>Ecclesiastes 12:1</b> Remember now thy Creator in the days of thy youth.</p><p><b>Isaiah 41:10</b> Fear thou not; for I am with thee: be not dismayed; for I am thy God: I will strengthen thee.</p></span><span class="face back"><p><b>Psalm 1:2</b> But his delight is in the law of the LORD; and in his law doth he meditate day and night.</p><p><b>Genesis 1:1</b> In the beginning God created the heaven and the earth.</p><p><b>Psalm 23:1</b> The LORD is my shepherd; I shall not want.</p></span></div><div class="leaf l17"><span class="face "><p><b>Psalm 23:2</b> He maketh me to lie down in green pastures: he leadeth me beside the still waters.</p><p><b>John 1:1</b> In the beginning was the Word, and the Word was with God, and the Word was God.</p><p><b>John 1:14</b> And the Word was made flesh, and dwelt among us.</p></span><span class="face back"><p><b>John 2:5</b> His mother saith unto the servants, Whatsoever he saith unto you, do it.</p><p><b>John 3:16</b> For God so loved the world, that he gave his only begotten Son, that whosoever believeth in him should not perish, but have everlasting life.</p><p><b>Luke 1:37</b> For with God nothing shall be impossible.</p></span></div><div class="leaf l18"><span class="face "><p><b>Luke 2:11</b> For unto you is born this day in the city of David a Saviour, which is Christ the Lord.</p><p><b>Psalm 119:105</b> Thy word is a lamp unto my feet, and a light unto my path.</p><p><b>Psalm 119:11</b> Thy word have I hid in mine heart, that I might not sin against thee.</p></span><span class="face back"><p><b>Proverbs 3:5</b> Trust in the LORD with all thine heart; and lean not unto thine own understanding.</p><p><b>Romans 8:28</b> And we know that all things work together for good to them that love God, to them who are the called according to his purpose.</p><p><b>Matthew 6:33</b> But seek ye first the kingdom of God, and his righteousness; and all these things shall be added unto you.</p></span></div><div class="leaf l19"><span class="face "><p><b>Philippians 4:13</b> I can do all things through Christ which strengtheneth me.</p><p><b>1 Timothy 4:12</b> Let no man despise thy youth; but be thou an example of the believers, in word, in conversation, in charity, in spirit, in faith, in purity.</p><p><b>2 Timothy 2:15</b> Study to shew thyself approved unto God, a workman that needeth not to be ashamed, rightly dividing the word of truth.</p></span><span class="face back"><p><b>Ecclesiastes 12:1</b> Remember now thy Creator in the days of thy youth.</p><p><b>Isaiah 41:10</b> Fear thou not; for I am with thee: be not dismayed; for I am thy God: I will strengthen thee.</p><p><b>Psalm 1:2</b> But his delight is in the law of the LORD; and in his law doth he meditate day and night.</p></span></div><div class="leaf l20"><span class="face "><p><b>Genesis 1:1</b> In the beginning God created the heaven and the earth.</p><p><b>Psalm 23:1</b> The LORD is my shepherd; I shall not want.</p><p><b>Psalm 23:2</b> He maketh me to lie down in green pastures: he leadeth me beside the still waters.</p></span><span class="face back"><p><b>John 1:1</b> In the beginning was the Word, and the Word was with God, and the Word was God.</p><p><b>John 1:14</b> And the Word was made flesh, and dwelt among us.</p><p><b>John 2:5</b> His mother saith unto the servants, Whatsoever he saith unto you, do it.</p></span></div><div class="leaf l21"><span class="face "><p><b>John 3:16</b> For God so loved the world, that he gave his only begotten Son, that whosoever believeth in him should not perish, but have everlasting life.</p><p><b>Luke 1:37</b> For with God nothing shall be impossible.</p><p><b>Luke 2:11</b> For unto you is born this day in the city of David a Saviour, which is Christ the Lord.</p></span><span class="face back"><p><b>Psalm 119:105</b> Thy word is a lamp unto my feet, and a light unto my path.</p><p><b>Psalm 119:11</b> Thy word have I hid in mine heart, that I might not sin against thee.</p><p><b>Proverbs 3:5</b> Trust in the LORD with all thine heart; and lean not unto thine own understanding.</p></span></div><div class="leaf l22"><span class="face "><p><b>Romans 8:28</b> And we know that all things work together for good to them that love God, to them who are the called according to his purpose.</p><p><b>Matthew 6:33</b> But seek ye first the kingdom of God, and his righteousness; and all these things shall be added unto you.</p><p><b>Philippians 4:13</b> I can do all things through Christ which strengtheneth me.</p></span><span class="face back"><p><b>1 Timothy 4:12</b> Let no man despise thy youth; but be thou an example of the believers, in word, in conversation, in charity, in spirit, in faith, in purity.</p><p><b>2 Timothy 2:15</b> Study to shew thyself approved unto God, a workman that needeth not to be ashamed, rightly dividing the word of truth.</p><p><b>Ecclesiastes 12:1</b> Remember now thy Creator in the days of thy youth.</p></span></div><div class="leaf l23"><span class="face "><p><b>Isaiah 41:10</b> Fear thou not; for I am with thee: be not dismayed; for I am thy God: I will strengthen thee.</p><p><b>Psalm 1:2</b> But his delight is in the law of the LORD; and in his law doth he meditate day and night.</p><p><b>Genesis 1:1</b> In the beginning God created the heaven and the earth.</p></span><span class="face back"><p><b>Psalm 23:1</b> The LORD is my shepherd; I shall not want.</p><p><b>Psalm 23:2</b> He maketh me to lie down in green pastures: he leadeth me beside the still waters.</p><p><b>John 1:1</b> In the beginning was the Word, and the Word was with God, and the Word was God.</p></span></div></div></div>
<div class="strata" aria-hidden="true"></div>
<header class="top">
  <div class="wrap top-in">
    <a class="brandset" href="{{ url_for('submit') }}"><img class="logo" src="{{ url_for('static', filename='rccg.png') }}" alt="RCCG logo" width="44" height="44"><img class="logo" src="{{ url_for('static', filename='r38ta.png') }}" alt="RCCG Region 38 Teens Affairs logo" width="48" height="48"><span class="brand">Region 38 Teens ERDD</span></a>
    <nav aria-label="Main">
      {% if is_admin %}
        <a href="{{ url_for('dashboard') }}">Questions{% if unseen %} <span class="count">{{ unseen }}</span>{% endif %}</a>
        <a href="{{ url_for('sessions') }}">Sessions</a>
        <a href="{{ url_for('archive') }}">Answers</a>
        <form method="post" action="{{ url_for('logout') }}" class="inline">
          <input type="hidden" name="_csrf" value="{{ csrf_token() }}">
          <button class="link" type="submit">Log out</button>
        </form>
      {% else %}
        <a href="{{ url_for('submit') }}">Ask</a>
        <a href="{{ url_for('archive') }}">Answers</a>
      {% endif %}
    </nav>
  </div>
</header>
<main class="wrap">
  {% with msgs = get_flashed_messages(with_categories=true) %}
    {% for kind, m in msgs %}<p class="flash {{ kind }}" role="status">{{ m }}</p>{% endfor %}
  {% endwith %}
  {% block content %}{% endblock %}
</main>
<footer class="wrap foot"><p>&copy; {{ year }} RCCG Region 38 Teens ERDD. All rights reserved.</p><p>RCCG Region 38 Teens ERDD: going beyond the surface of God's Word.</p></footer>
<script>
document.addEventListener('click', function (e) {
  var b = e.target.closest('[data-copy]');
  if (!b) return;
  var el = document.querySelector(b.getAttribute('data-copy'));
  var t = el.value !== undefined ? el.value : el.textContent;
  var label = b.textContent;
  function done() { b.textContent = 'Copied'; setTimeout(function () { b.textContent = label; }, 1500); }
  function fallback() {
    if (el.select) { el.select(); el.setSelectionRange(0, 99999); }
    try { document.execCommand('copy'); done(); } catch (x) {}
  }
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(t).then(done, fallback);
  } else { fallback(); }
});
</script>
<script>
(function(){
  if (window.matchMedia('(prefers-reduced-motion:reduce)').matches) return;
  var c = document.querySelector('.sparks');
  if (!c) return;
  var ctx = c.getContext('2d'), w, h, pts = [];
  function resize(){ w = c.width = window.innerWidth; h = c.height = window.innerHeight; }
  window.addEventListener('resize', resize); resize();
  for (var i = 0; i < 40; i++) {
    pts.push({x:Math.random()*w, y:Math.random()*h, r:Math.random()*2+1, s:Math.random()*0.5+0.1, a:Math.random()});
  }
  function draw(){
    ctx.clearRect(0,0,w,h);
    ctx.fillStyle = '#C9A227';
    for (var i = 0; i < pts.length; i++) {
      var p = pts[i];
      p.a += p.s;
      var alpha = (Math.sin(p.a) + 1) / 2;
      ctx.globalAlpha = 0.3 + 0.5 * alpha;
      ctx.beginPath(); ctx.arc(p.x, p.y, p.r, 0, Math.PI*2); ctx.fill();
    }
    requestAnimationFrame(draw);
  }
  draw();
})();
</script>
</body>
</html>"""

TEMPLATES["error.html"] = """{% extends "base.html" %}
{% block title %}{{ title }}{% endblock %}
{% block content %}
<section class="narrow">
  <h1>{{ title }}</h1>
  <p class="lead">{{ message }}</p>
  <p><a class="btn" href="{{ url_for('submit') }}">Go to the question page</a></p>
</section>
{% endblock %}"""

TEMPLATES["submit.html"] = """{% extends "base.html" %}
{% block title %}Ask a question | Digging Deep{% endblock %}
{% block content %}
<section class="narrow">
  <h1>Got a question about God's Word?</h1>
  <p class="lead">Send it here instead of the WhatsApp group. It goes to the coordinator, who researches it. The answer is shared with everyone and kept in the answers library.</p>
  {% if current %}<p class="session">Your question goes to <strong>{{ current.title }}</strong>.</p>{% endif %}
  {% if error %}<p class="flash error" role="alert">{{ error }}</p>{% endif %}
  <form method="post" class="stack" autocomplete="off">
    <input type="hidden" name="_csrf" value="{{ csrf_token() }}">
    <div class="hp" aria-hidden="true"><label>Website <input type="text" name="website" tabindex="-1" autocomplete="off"></label></div>
    <label for="body">Your question</label>
    <textarea id="body" name="body" rows="6" maxlength="2000" required placeholder="Write it however it comes to you. Long questions are fine.">{{ form.body }}</textarea>
    <label for="refs">Bible references <span class="opt">optional</span></label>
    <input id="refs" name="bible_refs" maxlength="300" value="{{ form.bible_refs }}" placeholder="For example: Romans 8:1, John 3:16">
    <label class="check"><input type="checkbox" id="anon" name="anonymous" value="1" {% if form.anonymous %}checked{% endif %}> Ask anonymously</label>
    <div id="namebox">
      <label for="name">Your name <span class="opt">optional</span></label>
      <input id="name" name="name" maxlength="80" value="{{ form.name }}">
      <p class="hint">Only the coordinator sees your name. It is never posted in the group.</p>
    </div>
    <button class="btn primary" type="submit">Send question</button>
  </form>
</section>
<script>
(function () {
  var a = document.getElementById('anon'), b = document.getElementById('namebox');
  function s() { b.hidden = a.checked; }
  a.addEventListener('change', s); s();
})();
</script>
{% endblock %}"""

TEMPLATES["thanks.html"] = """{% extends "base.html" %}
{% block title %}Question received | Digging Deep{% endblock %}
{% block content %}
<section class="narrow">
  <h1>Question received</h1>
  <p class="lead">The coordinator will research it. When it is answered, you will see it in the WhatsApp group and in the answers library.</p>
  <div class="btns">
    <a class="btn primary" href="{{ url_for('submit') }}">Ask another question</a>
    <a class="btn" href="{{ url_for('archive') }}">Browse answers</a>
  </div>
</section>
{% endblock %}"""

TEMPLATES["archive.html"] = """{% extends "base.html" %}
{% block title %}Answers | Digging Deep{% endblock %}
{% block content %}
<h1>Answers</h1>
<form method="get" class="filters">
  <input type="search" name="q" value="{{ f.q }}" placeholder="Search questions and answers" aria-label="Search">
  {% if cats %}
  <select name="category" aria-label="Topic">
    <option value="">All topics</option>
    {% for c in cats %}<option value="{{ c }}" {% if c == f.category %}selected{% endif %}>{{ c }}</option>{% endfor %}
  </select>
  {% endif %}
  <button class="btn" type="submit">Search</button>
</form>
{% if not items %}
  <p class="empty">{% if f.q or f.category %}Nothing matches that search. Try fewer words or pick all topics.{% else %}No answers yet. Published answers will appear here.{% endif %}</p>
{% endif %}
{% for r in items %}
<details class="qa">
  <summary>{{ r.body }}{% if r.category %}<span class="tag">{{ r.category }}</span>{% endif %}</summary>
  <div class="answer">
    <p class="pre">{{ r.answer }}</p>
    {% if r.answer_extra %}<p class="pre">{{ r.answer_extra }}</p>{% endif %}
    {% if r.answer_refs %}<p class="refs"><strong>Scripture:</strong> {{ r.answer_refs }}</p>{% endif %}
  </div>
</details>
{% endfor %}
{% endblock %}"""

TEMPLATES["login.html"] = """{% extends "base.html" %}
{% block title %}Log in | Digging Deep{% endblock %}
{% block content %}
<section class="narrow">
  <h1>Coordinator log in</h1>
  {% if error %}<p class="flash error" role="alert">{{ error }}</p>{% endif %}
  <form method="post" class="stack">
    <input type="hidden" name="_csrf" value="{{ csrf_token() }}">
    <label for="pw">Password</label>
    <input id="pw" type="password" name="password" required autofocus autocomplete="current-password">
    <button class="btn primary" type="submit">Log in</button>
  </form>
</section>
{% endblock %}"""

TEMPLATES["dashboard.html"] = """{% extends "base.html" %}
{% block title %}Questions | Digging Deep{% endblock %}
{% block content %}
<h1>Questions</h1>
<div class="sharebox">
  <label for="link">Submission link to share after Bible study</label>
  <div class="copyrow">
    <input id="link" readonly value="{{ request.host_url }}">
    <button class="btn" type="button" data-copy="#link">Copy link</button>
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
  <button class="btn" type="submit">Filter</button>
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
<p class="hint"><a href="{{ url_for('export') }}">Download all questions as CSV</a></p>
{% endblock %}"""

TEMPLATES["question.html"] = """{% extends "base.html" %}
{% block title %}Question {{ r.id }} | Digging Deep{% endblock %}
{% block content %}
<p><a class="back" href="{{ url_for('dashboard') }}">Back to questions</a></p>
<article class="card">
  <p><span class="st st-{{ r.status|replace(' ', '-')|lower }}">{{ r.status }}</span></p>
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
    <li><a href="{{ url_for('question', qid=s.id) }}">{{ s.body|truncate(110) }}</a> <span class="st st-{{ s.status|replace(' ', '-')|lower }}">{{ s.status }}</span> <span class="hint">number {{ s.id }}</span></li>
    {% endfor %}
  </ul>
</section>
{% endif %}
<form method="post" class="stack editor">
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
      <label for="dup">Same as question number <span class="opt">optional</span></label>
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
  <label for="notes">Research notes</label>
  <textarea id="notes" name="notes" rows="5" class="notes">{{ r.notes }}</textarea>
  <p class="hint">Research notes are private. They are never published or shown in the answers library.</p>
  <div class="btns">
    <button class="btn primary" type="submit" name="action" value="save">Save</button>
    <button class="btn" type="submit" name="action" value="answered">Mark as answered</button>
    <button class="btn" type="submit" name="action" value="published">Mark as published</button>
  </div>
  <p class="hint">Every button saves your changes first.</p>
</form>
<section class="card wa">
  <h2>WhatsApp message</h2>
  {% if wa %}
  <textarea id="wa" readonly rows="12">{{ wa }}</textarea>
  <div class="btns">
    <button type="button" class="btn primary" data-copy="#wa">Copy message</button>
    <a class="btn" href="{{ wa_url }}" target="_blank" rel="noopener">Open in WhatsApp</a>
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
<h1>Sessions</h1>
<p class="lead">New questions are filed under the current session. Add one each week.</p>
<form method="post" class="stack">
  <input type="hidden" name="_csrf" value="{{ csrf_token() }}">
  <input type="hidden" name="action" value="add">
  <label for="title">Session name</label>
  <input id="title" name="title" maxlength="80" required placeholder="For example: Week 14, Prayer">
  <button class="btn primary" type="submit">Add session</button>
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
