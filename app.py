#!/usr/bin/env python3
"""Line downtime tracker - backend.

Local run:  python3 app.py     (uses the SQLite file downtime.db, no extra packages)
Online run: set DATABASE_URL to a Postgres connection string (e.g. from Neon) and
            install requirements.txt. The data then lives in Postgres and survives
            every restart and redeploy.
"""
import hashlib, json, os, re, secrets, socket, sqlite3, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# Cloud servers run on UTC. Day boundaries on the dashboard must follow the factory clock.
os.environ.setdefault("TZ", "Asia/Bangkok")
if hasattr(time, "tzset"):
    time.tzset()

BASE = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.environ.get("DB_FILE", os.path.join(BASE, "downtime.db"))
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
PORT = int(os.environ.get("PORT", 8000))

if DATABASE_URL:
    import psycopg                      # only needed online (see requirements.txt)
    from psycopg.rows import dict_row

# ---------------------------------------------------------------- configuration
# LINES and TYPES only fill an EMPTY machine list on the very first start.
# After that, add and edit lines and machines in the app (admin account, Machines page):
# the database is the master list.
LINES = ["D11", "D12", "D14", "D22", "D23", "D25"]

# (machine type, short code).
TYPES = [
    ("Auto magazine", "MG"),
    ("Auto flip machine", "FL"),
    ("Auto dispensing machine", "DP"),
    ("Auto reflow", "RF"),
    ("Auto buffer", "BF"),
    ("Auto router 1", "R1"),
    ("Auto router 2", "R2"),
    ("Auto multi-function", "MF"),
]

# Choices for "head name of problem" when a repair is finished.
HEADS = ["Mechanical breakdown", "Electrical / sensor fault", "Software / program", "Pneumatic",
         "Planned maintenance", "Product / tool changeover", "Material shortage",
         "Quality issue / rework", "No operator", "Other"]

# username -> (default password, role). Only used when the account does not exist yet,
# so set ADMIN_PASSWORD / ME_PASSWORD / OPERATOR_PASSWORD before the first start.
USERS = {
    "admin": (os.environ.get("ADMIN_PASSWORD", "0000"), "admin"),
    "me": (os.environ.get("ME_PASSWORD", "1111"), "me"),
    "operator": (os.environ.get("OPERATOR_PASSWORD", "2222"), "operator"),
}

# The old "no" (machine number) columns stay in the tables so databases made earlier keep working.
# They are not used any more: nothing writes or shows them.
SCHEMA = """
CREATE TABLE IF NOT EXISTS users(username TEXT PRIMARY KEY, salt TEXT, pw TEXT, role TEXT);
CREATE TABLE IF NOT EXISTS lines(name TEXT PRIMARY KEY, pos INTEGER);
CREATE TABLE IF NOT EXISTS machines(id INTEGER PRIMARY KEY, line TEXT, type TEXT, code TEXT, "no" TEXT, UNIQUE(line, code));
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, machine_id INTEGER, line TEXT, type TEXT, "no" TEXT,
  status TEXT, requested_by TEXT, requested_ts INTEGER, owner TEXT, start_ts INTEGER, end_ts INTEGER,
  head TEXT, root_cause TEXT, action TEXT);
CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, username TEXT, role TEXT, ts INTEGER);
CREATE TABLE IF NOT EXISTS cases(id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, problem TEXT, solution TEXT, author TEXT, ts INTEGER);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS machine_types(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE, code TEXT);
"""

# Postgres version of the same tables: auto-numbering ids, and 64-bit numbers for timestamps.
PG_SCHEMA = SCHEMA.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY").replace("INTEGER", "BIGINT")


def hash_pw(pw, salt):
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 100_000).hex()


class DB:
    """Same small interface for SQLite (local) and Postgres (online)."""

    def __init__(self, conn, pg):
        self.conn, self.pg = conn, pg

    def execute(self, sql, params=()):
        if self.pg:
            sql = sql.replace("?", "%s")
        return self.conn.execute(sql, params)

    def commit(self):
        self.conn.commit()

    def close(self):
        self.conn.close()


def connect():
    if DATABASE_URL:
        return DB(psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=15), True)
    conn = sqlite3.connect(DB_FILE, timeout=10)
    conn.row_factory = sqlite3.Row
    return DB(conn, False)


def init_db():
    db = connect()
    for statement in (PG_SCHEMA if db.pg else SCHEMA).split(";"):
        if statement.strip():
            db.execute(statement)
    for name, (pw, role) in USERS.items():
        if not db.execute("SELECT 1 FROM users WHERE username=?", (name,)).fetchone():
            salt = secrets.token_hex(16)
            db.execute("INSERT INTO users VALUES(?,?,?,?)", (name, salt, hash_pw(pw, salt), role))
    # Starter machine list: created once, on a brand-new database only. After that the machines
    # belong to you: whatever you add, edit or delete in the app is never changed on restart.
    if not db.execute("SELECT 1 FROM meta WHERE key='seeded'").fetchone():
        if not db.execute("SELECT 1 FROM machines LIMIT 1").fetchone():
            mid = 0
            for line in LINES:
                for type_, code in TYPES:
                    mid += 1
                    db.execute("INSERT INTO machines(id,line,type,code) VALUES(?,?,?,?)", (mid, line, type_, code))
        db.execute("INSERT INTO meta(key,value) VALUES('seeded','1')")
    sync_lines(db)
    sync_types(db)
    db.commit()
    db.close()


def sync_lines(db):
    """Make sure every line that has machines is in the lines table (older databases had no lines table)."""
    have = {r["name"] for r in db.execute("SELECT name FROM lines").fetchall()}
    pos = db.execute("SELECT COALESCE(MAX(pos),0) AS n FROM lines").fetchone()["n"]
    for m in db.execute("SELECT line FROM machines ORDER BY id").fetchall():
        if m["line"] not in have:
            pos += 1
            have.add(m["line"])
            db.execute("INSERT INTO lines(name,pos) VALUES(?,?)", (m["line"], pos))


def get_lines(db):
    return [r["name"] for r in db.execute("SELECT name FROM lines ORDER BY pos, name").fetchall()]


def clean_line(name):
    """Line name check. Returns (name, None) or (None, error message)."""
    name = re.sub(r"\s+", " ", str(name or "")).strip().upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9 _/.-]{0,19}", name):
        return None, "Line name: letters, numbers, space, - _ / . only, up to 20 characters"
    return name, None


def type_codes(db):
    """Machine types with their short codes, in the order they first appear."""
    codes = {}
    for m in db.execute("SELECT type, code FROM machines ORDER BY id").fetchall():
        codes.setdefault(m["type"], m["code"])
    for r in db.execute("SELECT name, code FROM machine_types ORDER BY id").fetchall():  # types with no machine yet
        codes.setdefault(r["name"], r["code"])
    return codes


def sync_types(db):
    """Keep every machine type in the machine_types list, so a type stays when its last machine is deleted."""
    have = {r["name"] for r in db.execute("SELECT name FROM machine_types").fetchall()}
    for t, code in type_codes(db).items():
        if t not in have:
            db.execute("INSERT INTO machine_types(name, code) VALUES(?,?)", (t, code))


def auto_code(db, type_):
    """Short code for a new machine type: the initials of its words (Auto reflow -> AR), made unique."""
    words = re.findall(r"[A-Za-z0-9]+", type_)
    base = ("".join(w[0] for w in words) if len(words) > 1 else (words[0][:3] if words else "M")).upper()[:8] or "M"
    used = {r["code"] for r in db.execute("SELECT DISTINCT code FROM machines WHERE type<>?", (type_,)).fetchall()}
    used |= {r["code"] for r in db.execute("SELECT code FROM machine_types WHERE name<>?", (type_,)).fetchall()}
    code, n = base, 1
    while code in used:
        n += 1
        code = f"{base}{n}"
    return code


def next_code(db, line, type_, machine_id=0):
    """Free code for a machine of this type on this line: the type's code, then CODE2, CODE3, ..."""
    base = type_codes(db).get(type_) or auto_code(db, type_)
    other = {r["code"] for r in db.execute("SELECT code FROM machines WHERE type<>?", (type_,)).fetchall()}
    other |= {r["code"] for r in db.execute("SELECT code FROM machine_types WHERE name<>?", (type_,)).fetchall()}
    taken = {r["code"] for r in db.execute("SELECT code FROM machines WHERE line=? AND id<>?", (line, machine_id)).fetchall()}
    code, n = base, 1
    while code in taken or (n > 1 and code in other):
        n += 1
        code = f"{base}{n}"
    return code


def ordered_names(machines):
    """Lines and machine types in the order they first appear in the machine list."""
    lines, types = [], []
    for m in machines:
        if m["line"] not in lines:
            lines.append(m["line"])
        if m["type"] not in types:
            types.append(m["type"])
    return lines, types


def machine_fields(db, b, machine_id=None):
    """Check the add/edit machine form. Returns ((line, type, code), None) or (None, error message)."""
    line = str(b.get("line", "")).strip().upper()
    type_ = str(b.get("type", "")).strip()
    code = str(b.get("code", "")).strip().upper()
    if not line or not type_:
        return None, "Select the line and enter the machine type"
    if not db.execute("SELECT 1 FROM lines WHERE name=?", (line,)).fetchone():
        return None, f"Line {line} does not exist. Add the line first"
    if not code:  # every machine on a line needs its own code: take the next free one for this type
        code = next_code(db, line, type_, machine_id or 0)
    if not re.fullmatch(r"[A-Z0-9_-]{1,10}", code):
        return None, "Short code: letters and numbers only, up to 10 characters"
    if len(line) > 20 or len(type_) > 60:
        return None, "Text is too long"
    if db.execute("SELECT 1 FROM machines WHERE line=? AND code=? AND id<>?",
                  (line, code, machine_id or 0)).fetchone():
        return None, f"Line {line} already has a machine with code {code}"
    return (line, type_, code), None


# ---------------------------------------------------------------- queries
def machine_list(db):
    open_events = {r["machine_id"]: r for r in db.execute(
        "SELECT * FROM events WHERE status IN ('requested','stopped')")}
    out = []
    for m in db.execute("SELECT * FROM machines ORDER BY id"):
        e = open_events.get(m["id"])
        item = dict(m)
        item.pop("no", None)
        item["status"] = e["status"] if e else "running"
        item["event"] = {k: v for k, v in dict(e).items() if k != "no"} if e else None
        out.append(item)
    return out


def day_start(t, plus_days=0):
    lt = time.localtime(t)
    return int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + plus_days, 0, 0, 0, 0, 0, -1)))


def dashboard(db, q):
    """Summary for the period ?from=<epoch>&to=<epoch>. Downtime is clipped to the period."""
    now = int(time.time())

    def num(key, default):
        try:
            return int(float(q.get(key, [default])[0]))
        except (TypeError, ValueError):
            return default

    start, end = num("from", now - 7 * 86400), num("to", now)
    if end <= start:
        end = start + 86400
    end = min(end, now)
    ms = machine_list(db)
    lines, types = get_lines(db), ordered_names(ms)[1]
    for r in db.execute("SELECT DISTINCT line, type FROM events").fetchall():  # renamed or older lines/types in history
        if r["line"] and r["line"] not in lines:
            lines.append(r["line"])
        if r["type"] and r["type"] not in types:
            types.append(r["type"])
    counts ={"total": len(ms), "running": 0, "stopped": 0, "requested": 0}
    for m in ms:
        counts[m["status"]] += 1
    by_line, by_type, by_head, by_machine = {}, {}, {}, {}
    spans, total_s, repair, repair_n = [], 0, 0, 0
    for r in db.execute("SELECT * FROM events WHERE status IN ('stopped','closed') AND start_ts<? AND COALESCE(end_ts,?)>?",
                        (end, now, start)):
        s_, e_ = max(r["start_ts"], start), min(r["end_ts"] or now, end)
        dur = max(0, e_ - s_)
        spans.append((s_, e_, r["line"]))
        total_s += dur
        for d, k in ((by_line, r["line"]), (by_type, r["type"]), (by_machine, f'{r["line"]} {r["type"]}')):
            d.setdefault(k, [0, 0, {}])
            d[k][0] += dur
            d[k][1] += 1
            d[k][2][r["line"]] = d[k][2].get(r["line"], 0) + dur
        if r["head"]:
            h = by_head.setdefault(r["head"], [0, 0, {}])
            h[0] += dur
            h[1] += 1
            h[2][r["line"]] = h[2].get(r["line"], 0) + dur
        if r["end_ts"] and start <= r["end_ts"] <= end:
            repair += r["end_ts"] - r["start_ts"]
            repair_n += 1

    by_day = []
    if end - start <= 92 * 86400:
        d0 = day_start(start)
        while d0 < end:
            d1 = day_start(d0, 1)
            per = {}
            for s_, e_, ln in spans:
                v = max(0, min(e_, d1) - max(s_, d0))
                if v:
                    per[ln] = per.get(ln, 0) + v
            by_day.append({"t": d0, "seconds": sum(per.values()), "lines": per})
            d0 = d1

    def rows(d, order=None, top=None):
        items = [{"name": k, "seconds": v[0], "count": v[1], "lines": v[2]} for k, v in d.items()]
        if order:
            items = [next((i for i in items if i["name"] == n), {"name": n, "seconds": 0, "count": 0, "lines": {}}) for n in order]
        else:
            items.sort(key=lambda i: -i["seconds"])
        return items[:top] if top else items

    stopped_now = [{"line": m["line"], "type": m["type"], "owner": m["event"]["owner"],
                    "start_ts": m["event"]["start_ts"]} for m in ms if m["status"] == "stopped"]
    return {"now": now, "period": {"from": start, "to": end}, "counts": counts,
            "total": {"events": len(spans), "seconds": total_s},
            "mttr": (repair // repair_n) if repair_n else 0,
            "by_line": rows(by_line, lines), "by_type": rows(by_type, types),
            "by_head": rows(by_head), "top_machines": rows(by_machine, top=5),
            "by_day": by_day, "stopped_now": stopped_now}


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "Downtime/1.0"

    def log_message(self, fmt, *args):
        pass

    def reply(self, obj, code=200):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return {}

    def current_user(self, db):
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return None
        row = db.execute("SELECT * FROM sessions WHERE token=?", (auth[7:],)).fetchone()
        return dict(row) if row else None

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_DELETE(self):
        self.route("DELETE")

    def do_HEAD(self):
        # Uptime monitors often use HEAD. Answer 200 so the service counts as alive.
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def route(self, method):
        parsed = urlparse(self.path)
        path, self.query = parsed.path, parse_qs(parsed.query)
        if path == "/healthz":
            return self.reply({"ok": True})
        if not path.startswith("/api/"):
            return self.static(path)
        db = None
        try:
            db = connect()
            self.api(db, method, path[5:].strip("/"))
        except Exception as exc:  # keep the server alive on any bug
            self.reply({"error": f"Server error: {exc}"}, 500)
        finally:
            if db:
                db.close()

    def static(self, path):
        if path in ("/", "/index.html"):
            with open(os.path.join(BASE, "index.html"), "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif path == "/favicon.ico":  # browsers ask for it; answering keeps the browser console clean
            self.send_response(204)
            self.end_headers()
        else:
            self.reply({"error": "Not found"}, 404)

    def api(self, db, method, p):
        now = int(time.time())
        if method == "POST" and p == "login":
            b = self.body()
            u = db.execute("SELECT * FROM users WHERE username=?", (str(b.get("username", "")).strip().lower(),)).fetchone()
            if not u or hash_pw(str(b.get("password", "")), u["salt"]) != u["pw"]:
                return self.reply({"error": "Wrong username or password"}, 401)
            token = secrets.token_hex(24)
            db.execute("INSERT INTO sessions VALUES(?,?,?,?)", (token, u["username"], u["role"], now))
            db.commit()
            return self.reply({"token": token, "username": u["username"], "role": u["role"]})

        user = self.current_user(db)
        if not user:
            return self.reply({"error": "Please sign in"}, 401)
        role, name = user["role"], user["username"]

        def need(*roles):
            if role not in roles:
                self.reply({"error": "Your account cannot do this"}, 403)
                return False
            return True

        if method == "GET" and p == "config":
            codes = type_codes(db)
            lines = get_lines(db)
            all_lines, all_types = list(lines), list(codes)  # plus deleted or renamed ones that history still uses
            for r in db.execute("SELECT DISTINCT line, type FROM events").fetchall():
                if r["line"] and r["line"] not in all_lines:
                    all_lines.append(r["line"])
                if r["type"] and r["type"] not in all_types:
                    all_types.append(r["type"])
            return self.reply({"lines": lines, "types": list(codes), "type_codes": codes, "heads": HEADS,
                               "all_lines": all_lines, "all_types": all_types,
                               "username": name, "role": role, "now": now,
                               "users": [r["username"] for r in db.execute("SELECT username FROM users ORDER BY username")]})
        if method == "POST" and p == "logout":
            db.execute("DELETE FROM sessions WHERE token=?", (self.headers["Authorization"][7:],))
            db.commit()
            return self.reply({"ok": True})
        if method == "GET" and p == "machines":
            return self.reply({"now": now, "machines": machine_list(db)})

        # Add a line: POST /api/lines  {name, add_types, copy_from}
        #   add_types=true also adds one machine of every existing machine type to the new line.
        #   copy_from="D11" gives the new line the same machines as line D11.
        if method == "POST" and p == "lines":
            if not need("admin"):
                return
            b = self.body()
            line, err = clean_line(b.get("name"))
            if err:
                return self.reply({"error": err}, 400)
            if db.execute("SELECT 1 FROM lines WHERE name=?", (line,)).fetchone():
                return self.reply({"error": f"Line {line} already exists"}, 409)
            pos = db.execute("SELECT COALESCE(MAX(pos),0)+1 AS n FROM lines").fetchone()["n"]
            db.execute("INSERT INTO lines(name,pos) VALUES(?,?)", (line, pos))
            added = 0
            src = str(b.get("copy_from") or "").strip()
            if src and not db.execute("SELECT 1 FROM lines WHERE name=?", (src,)).fetchone():
                return self.reply({"error": f"Line {src} not found"}, 404)
            if src:
                to_add = [(r["type"], r["code"]) for r in db.execute("SELECT type, code FROM machines WHERE line=? ORDER BY id", (src,)).fetchall()]
            elif b.get("add_types"):
                to_add = list(type_codes(db).items())
            else:
                to_add = []
            mid = db.execute("SELECT COALESCE(MAX(id),0) AS n FROM machines").fetchone()["n"]
            for type_, code in to_add:
                mid += 1
                added += 1
                db.execute("INSERT INTO machines(id,line,type,code) VALUES(?,?,?,?)", (mid, line, type_, code))
            db.commit()
            return self.reply({"ok": True, "name": line, "machines_added": added})

        # Rename a line: POST /api/lines/edit  {old, name, rename_history}
        #   Moves every machine of the line to the new name. rename_history=true also renames
        #   the line in past records, so the dashboard counts old and new records together.
        if method == "POST" and p == "lines/edit":
            if not need("admin"):
                return
            b = self.body()
            old = str(b.get("old", "")).strip()
            if not db.execute("SELECT 1 FROM lines WHERE name=?", (old,)).fetchone():
                return self.reply({"error": "Line not found"}, 404)
            line, err = clean_line(b.get("name"))
            if err:
                return self.reply({"error": err}, 400)
            if line != old:
                if db.execute("SELECT 1 FROM lines WHERE name=?", (line,)).fetchone():
                    return self.reply({"error": f"Line {line} already exists"}, 409)
                db.execute("UPDATE lines SET name=? WHERE name=?", (line, old))
                db.execute("UPDATE machines SET line=? WHERE line=?", (line, old))
                if b.get("rename_history"):
                    db.execute("UPDATE events SET line=? WHERE line=?", (line, old))
                db.commit()
            return self.reply({"ok": True, "name": line})

        # Delete a line: POST /api/lines/delete  {name, delete_machines}
        #   A line that still has machines is only deleted together with them (delete_machines=true).
        #   Nothing is deleted while one of its machines has an open request or stop. History stays.
        if method == "POST" and p == "lines/delete":
            if not need("admin"):
                return
            b = self.body()
            name_ = str(b.get("name", "")).strip()
            if not db.execute("SELECT 1 FROM lines WHERE name=?", (name_,)).fetchone():
                return self.reply({"error": "Line not found"}, 404)
            sync_types(db)
            n = db.execute("SELECT COUNT(*) AS n FROM machines WHERE line=?", (name_,)).fetchone()["n"]
            if n and not b.get("delete_machines"):
                return self.reply({"error": f"Line {name_} still has {n} machines. Tick the box to delete them too"}, 409)
            if db.execute("SELECT 1 FROM events WHERE status IN ('requested','stopped') "
                          "AND machine_id IN (SELECT id FROM machines WHERE line=?)", (name_,)).fetchone():
                return self.reply({"error": f"A machine on line {name_} has an open request or stop. Finish it first"}, 409)
            db.execute("DELETE FROM machines WHERE line=?", (name_,))
            db.execute("DELETE FROM lines WHERE name=?", (name_,))
            db.commit()
            return self.reply({"ok": True, "machines_deleted": n})

        # Machine types: add POST /api/types {name, code, lines}, edit POST /api/types/edit {old, name, code,
        # rename_history}, delete POST /api/types/delete {name, delete_machines}.
        #   A type can exist without any machine. "lines" puts one machine of the new type on each of those lines.
        #   A code belongs to one type only. Renaming or recoding a type changes it on all its machines.
        if method == "POST" and p in ("types", "types/edit", "types/delete"):
            if not need("admin"):
                return
            b = self.body()
            sync_types(db)
            codes = type_codes(db)

            def clean_type():
                t = re.sub(r"\s+", " ", str(b.get("name", ""))).strip()
                if not t:
                    return None, "Enter the machine type name"
                if len(t) > 60:
                    return None, "Text is too long"
                return t, None

            def code_for(t, old=None):
                c = str(b.get("code", "")).strip().upper() or (codes.get(old) if old and t == old else "") or auto_code(db, t)
                if not re.fullmatch(r"[A-Z0-9_-]{1,10}", c):
                    return None, "Short code: letters and numbers only, up to 10 characters"
                other = "SELECT 1 FROM machines WHERE code=? AND type<>?"
                if db.execute(other, (c, t if not old else old)).fetchone() or db.execute(
                        "SELECT 1 FROM machine_types WHERE code=? AND name<>? AND name<>?", (c, t, old or t)).fetchone():
                    return None, f"Code {c} is already used by another machine type"
                return c, None

            if p == "types":
                t, err = clean_type()
                if err:
                    return self.reply({"error": err}, 400)
                if t.lower() in {k.lower() for k in codes}:
                    return self.reply({"error": f"A machine type called {t} already exists"}, 409)
                code, err = code_for(t)
                if err:
                    return self.reply({"error": err}, 400)
                targets = []
                for ln in b.get("lines") or []:
                    ln = str(ln).strip()
                    if not db.execute("SELECT 1 FROM lines WHERE name=?", (ln,)).fetchone():
                        return self.reply({"error": f"Line {ln} does not exist"}, 400)
                    if ln not in targets:
                        targets.append(ln)
                db.execute("INSERT INTO machine_types(name, code) VALUES(?,?)", (t, code))
                mid = db.execute("SELECT COALESCE(MAX(id),0) AS n FROM machines").fetchone()["n"]
                for ln in targets:
                    mid += 1
                    db.execute("INSERT INTO machines(id,line,type,code) VALUES(?,?,?,?)", (mid, ln, t, code))
                db.commit()
                return self.reply({"ok": True, "name": t, "code": code, "machines_added": len(targets)})

            old = str(b.get("old" if p == "types/edit" else "name", "")).strip()
            if old not in codes:
                return self.reply({"error": "Machine type not found"}, 404)

            if p == "types/edit":
                t, err = clean_type()
                if err:
                    return self.reply({"error": err}, 400)
                if t != old and t.lower() in {k.lower() for k in codes}:
                    return self.reply({"error": f"A machine type called {t} already exists"}, 409)
                code, err = code_for(t, old)
                if err:
                    return self.reply({"error": err}, 400)
                if (t, code) != (old, codes[old]):
                    oc = codes[old]
                    for r in db.execute("SELECT id, code FROM machines WHERE type=?", (old,)).fetchall():
                        c = r["code"]
                        if code != oc and c.startswith(oc) and (c == oc or c[len(oc):].isdigit()):
                            c = code + c[len(oc):]  # RF2 -> NEW2: each machine keeps its own number
                        db.execute("UPDATE machines SET type=?, code=? WHERE id=?", (t, c, r["id"]))
                    db.execute("UPDATE machine_types SET name=?, code=? WHERE name=?", (t, code, old))
                    if t != old and b.get("rename_history"):
                        db.execute("UPDATE events SET type=? WHERE type=?", (t, old))
                    db.commit()
                return self.reply({"ok": True, "name": t, "code": code})

            n = db.execute("SELECT COUNT(*) AS n FROM machines WHERE type=?", (old,)).fetchone()["n"]
            if n and not b.get("delete_machines"):
                return self.reply({"error": f"{old} is used by {n} machines. Tick the box to delete them too"}, 409)
            if db.execute("SELECT 1 FROM events WHERE status IN ('requested','stopped') "
                          "AND machine_id IN (SELECT id FROM machines WHERE type=?)", (old,)).fetchone():
                return self.reply({"error": "One of these machines has an open request or stop. Finish it first"}, 409)
            db.execute("DELETE FROM machines WHERE type=?", (old,))
            db.execute("DELETE FROM machine_types WHERE name=?", (old,))
            db.commit()
            return self.reply({"ok": True, "machines_deleted": n})

        # Add several machines to a line: POST /api/machines/bulk  {line, types: ["Auto reflow", ...]}
        #   A machine type the line already has is skipped. New types get a short code automatically.
        if method == "POST" and p == "machines/bulk":
            if not need("admin"):
                return
            b = self.body()
            line = str(b.get("line", "")).strip().upper()
            if not db.execute("SELECT 1 FROM lines WHERE name=?", (line,)).fetchone():
                return self.reply({"error": f"Line {line} does not exist. Add the line first"}, 400)
            names = []
            for t in b.get("types") or []:
                t = re.sub(r"\s+", " ", str(t)).strip()
                if t:
                    names.append(t)
            if not names:
                return self.reply({"error": "Enter at least one machine type"}, 400)
            if any(len(t) > 60 for t in names):
                return self.reply({"error": "Text is too long"}, 400)
            mid = db.execute("SELECT COALESCE(MAX(id),0) AS n FROM machines").fetchone()["n"]
            added, skipped = 0, []
            for t in names:
                code = next_code(db, line, t)
                mid += 1
                added += 1
                db.execute("INSERT INTO machines(id,line,type,code) VALUES(?,?,?,?)", (mid, line, t, code))
            db.commit()
            return self.reply({"ok": True, "added": added, "skipped": skipped})

        # Delete a machine: DELETE /api/machines/<id>  (not while it has an open request or stop; history stays)
        m = re.fullmatch(r"machines/(\d+)", p)
        if method == "DELETE" and m:
            if not need("admin"):
                return
            mid = int(m.group(1))
            if not db.execute("SELECT 1 FROM machines WHERE id=?", (mid,)).fetchone():
                return self.reply({"error": "Machine not found"}, 404)
            if db.execute("SELECT 1 FROM events WHERE machine_id=? AND status IN ('requested','stopped')", (mid,)).fetchone():
                return self.reply({"error": "This machine has an open request or stop. Finish it first"}, 409)
            sync_types(db)
            db.execute("DELETE FROM machines WHERE id=?", (mid,))
            db.commit()
            return self.reply({"ok": True})

        # Add a machine: POST /api/machines  {line, type, code}
        # Edit a machine: POST /api/machines/<id>  {line, type, code, all_lines, rename_history}
        # code may be left empty: an existing machine type keeps its code, a new type gets one automatically.
        #   all_lines=true (edit only) renames the type and code on every line; rename_history=true
        #   also renames the type in past records so the dashboard counts them together.
        m = re.fullmatch(r"machines(?:/(\d+))?", p)
        if method == "POST" and m:
            if not need("admin"):
                return
            mid = int(m.group(1)) if m.group(1) else None
            sync_types(db)
            if mid and not db.execute("SELECT 1 FROM machines WHERE id=?", (mid,)).fetchone():
                return self.reply({"error": "Machine not found"}, 404)
            b = self.body()
            vals, err = machine_fields(db, b, mid)
            if err:
                return self.reply({"error": err}, 400)
            if mid:
                old = db.execute("SELECT type FROM machines WHERE id=?", (mid,)).fetchone()["type"]
                group = []
                if b.get("all_lines") and vals[1] != old:
                    if vals[1] in type_codes(db):
                        return self.reply({"error": f"A machine type called {vals[1]} already exists"}, 400)
                    group = [r["id"] for r in db.execute("SELECT id FROM machines WHERE type=? AND id<>?", (old, mid)).fetchall()]
                db.execute("UPDATE machines SET line=?, type=?, code=? WHERE id=?", vals + (mid,))
                if group:
                    db.execute("UPDATE machines SET type=? WHERE type=? AND id<>?", (vals[1], old, mid))
                    db.execute("UPDATE machine_types SET name=? WHERE name=?", (vals[1], old))
                    if b.get("rename_history"):
                        db.execute("UPDATE events SET type=? WHERE type=?", (vals[1], old))
            else:
                mid = db.execute("SELECT COALESCE(MAX(id),0)+1 AS n FROM machines").fetchone()["n"]
                db.execute("INSERT INTO machines(id,line,type,code) VALUES(?,?,?,?)", (mid,) + vals)
            db.commit()
            return self.reply({"ok": True, "id": mid})
        if method == "GET" and p == "dashboard":
            return self.reply(dashboard(db, self.query))

        if method == "POST" and p == "request":
            if not need("operator", "admin"):
                return
            m = db.execute("SELECT * FROM machines WHERE id=?", (self.body().get("machine_id"),)).fetchone()
            if not m:
                return self.reply({"error": "Machine not found"}, 404)
            if db.execute("SELECT 1 FROM events WHERE machine_id=? AND status IN ('requested','stopped')", (m["id"],)).fetchone():
                return self.reply({"error": "This machine already has an open request or stop"}, 409)
            db.execute("INSERT INTO events(machine_id,line,type,status,requested_by,requested_ts) VALUES(?,?,?,?,?,?)",
                       (m["id"], m["line"], m["type"], "requested", name, now))
            db.commit()
            return self.reply({"ok": True})

        if method == "POST" and p == "dismiss":
            e = db.execute("SELECT * FROM events WHERE id=? AND status='requested'", (self.body().get("event_id"),)).fetchone()
            if not e:
                return self.reply({"error": "Request not found"}, 404)
            if role == "operator" and e["requested_by"] != name:
                return self.reply({"error": "You can only cancel your own request"}, 403)
            db.execute("DELETE FROM events WHERE id=?", (e["id"],))
            db.commit()
            return self.reply({"ok": True})

        if method == "POST" and p == "stop":
            if not need("me", "admin"):
                return
            b = self.body()
            owner = str(b.get("owner", "")).strip()
            if not owner:
                return self.reply({"error": "Enter the owner name before stopping the machine"}, 400)
            m = db.execute("SELECT * FROM machines WHERE id=?", (b.get("machine_id"),)).fetchone()
            if not m:
                return self.reply({"error": "Machine not found"}, 404)
            e = db.execute("SELECT * FROM events WHERE machine_id=? AND status IN ('requested','stopped')", (m["id"],)).fetchone()
            if e and e["status"] == "stopped":
                return self.reply({"error": "Machine is already stopped"}, 409)
            if e:
                db.execute("UPDATE events SET status='stopped', owner=?, start_ts=? WHERE id=?", (owner, now, e["id"]))
            else:
                db.execute("INSERT INTO events(machine_id,line,type,status,owner,start_ts) VALUES(?,?,?,?,?,?)",
                           (m["id"], m["line"], m["type"], "stopped", owner, now))
            db.commit()
            return self.reply({"ok": True})

        if method == "POST" and p == "run":
            if not need("me", "admin"):
                return
            b = self.body()
            head, cause, action = (str(b.get(k, "")).strip() for k in ("head", "root_cause", "action"))
            if not (head and cause and action):
                return self.reply({"error": "Select the problem head and fill in root cause and action"}, 400)
            e = db.execute("SELECT * FROM events WHERE id=? AND status='stopped'", (b.get("event_id"),)).fetchone()
            if not e:
                return self.reply({"error": "Stopped machine not found"}, 404)
            db.execute("UPDATE events SET status='closed', end_ts=?, head=?, root_cause=?, action=? WHERE id=?",
                       (now, head, cause, action, e["id"]))
            db.commit()
            return self.reply({"ok": True})

        if method == "GET" and p == "history":
            rows = [{k: v for k, v in dict(r).items() if k != "no"}
                    for r in db.execute("SELECT * FROM events ORDER BY COALESCE(start_ts, requested_ts) DESC")]
            return self.reply({"now": now, "events": rows})

        m = re.fullmatch(r"history/(\d+)", p)
        if method == "DELETE" and m:
            if not need("admin"):
                return
            db.execute("DELETE FROM events WHERE id=?", (m.group(1),))
            db.commit()
            return self.reply({"ok": True})

        if method == "GET" and p == "cases":
            return self.reply({"cases": [dict(r) for r in db.execute("SELECT * FROM cases ORDER BY ts DESC")]})
        if method == "POST" and p == "cases":
            if not need("me", "admin"):
                return
            b = self.body()
            t, pr, so = (str(b.get(k, "")).strip() for k in ("title", "problem", "solution"))
            if not (t and pr and so):
                return self.reply({"error": "Fill in title, problem and how to solve"}, 400)
            db.execute("INSERT INTO cases(title,problem,solution,author,ts) VALUES(?,?,?,?,?)", (t, pr, so, name, now))
            db.commit()
            return self.reply({"ok": True})
        m = re.fullmatch(r"cases/(\d+)", p)
        if method == "DELETE" and m:
            if not need("admin"):
                return
            db.execute("DELETE FROM cases WHERE id=?", (m.group(1),))
            db.commit()
            return self.reply({"ok": True})

        self.reply({"error": "Not found"}, 404)


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "your-computer-ip"


if __name__ == "__main__":
    init_db()
    where = "Postgres (DATABASE_URL)" if DATABASE_URL else f"SQLite file {DB_FILE}"
    print(f"Downtime tracker running. Database: {where}\n  This computer: http://localhost:{PORT}\n  Other devices: http://{lan_ip()}:{PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
