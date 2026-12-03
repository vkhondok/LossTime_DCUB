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
LINES = ["D11", "D12", "D14", "D22", "D23", "D25"]

# (machine type, short code). Add a row here to add a machine type to every line.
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

# Real machine numbers. Key is "LINE|CODE". Anything not listed gets LINE-CODE-01.
# Example:  "D11|RF": "RF-0231",
MACHINE_NO = {"D11|RF": "RF-0231",}

# Choices for "head name of problem" when a repair is finished.
HEADS = ["Mechanical breakdown", "Electrical / sensor fault", "Software / program", "Pneumatic",
         "Planned maintenance", "Product / tool changeover", "Material shortage",
         "Quality issue / rework", "No operator", "Other"]

# username -> (default password, role). Change these after the first login.
USERS = {
    "admin": (os.environ.get("ADMIN_PASSWORD", "0000"), "admin"),
    "me": (os.environ.get("ME_PASSWORD", "1111"), "me"),
    "operator": (os.environ.get("OPERATOR_PASSWORD", "2222"), "operator"),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(username TEXT PRIMARY KEY, salt TEXT, pw TEXT, role TEXT);
CREATE TABLE IF NOT EXISTS machines(id INTEGER PRIMARY KEY, line TEXT, type TEXT, code TEXT, "no" TEXT, UNIQUE(line, code));
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, machine_id INTEGER, line TEXT, type TEXT, "no" TEXT,
  status TEXT, requested_by TEXT, requested_ts INTEGER, owner TEXT, start_ts INTEGER, end_ts INTEGER,
  head TEXT, root_cause TEXT, action TEXT);
CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, username TEXT, role TEXT, ts INTEGER);
CREATE TABLE IF NOT EXISTS cases(id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, problem TEXT, solution TEXT, author TEXT, ts INTEGER);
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
    mid = 0
    for line in LINES:
        for type_, code in TYPES:
            mid += 1
            no = MACHINE_NO.get(f"{line}|{code}", f"{line}-{code}-01")
            db.execute(
                "INSERT INTO machines(id,line,type,code,\"no\") VALUES(?,?,?,?,?) "
                "ON CONFLICT(line,code) DO UPDATE SET type=excluded.type, \"no\"=excluded.\"no\"",
                (mid, line, type_, code, no))
    db.commit()
    db.close()


# ---------------------------------------------------------------- queries
def machine_list(db):
    open_events = {r["machine_id"]: r for r in db.execute(
        "SELECT * FROM events WHERE status IN ('requested','stopped')")}
    out = []
    for m in db.execute("SELECT * FROM machines ORDER BY id"):
        e = open_events.get(m["id"])
        item = dict(m)
        item["status"] = e["status"] if e else "running"
        item["event"] = dict(e) if e else None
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
    counts = {"total": len(ms), "running": 0, "stopped": 0, "requested": 0}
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
        for d, k in ((by_line, r["line"]), (by_type, r["type"]), (by_machine, f'{r["line"]} {r["type"]} ({r["no"]})')):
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

    stopped_now = [{"line": m["line"], "type": m["type"], "no": m["no"], "owner": m["event"]["owner"],
                    "start_ts": m["event"]["start_ts"]} for m in ms if m["status"] == "stopped"]
    return {"now": now, "period": {"from": start, "to": end}, "counts": counts,
            "total": {"events": len(spans), "seconds": total_s},
            "mttr": (repair // repair_n) if repair_n else 0,
            "by_line": rows(by_line, LINES), "by_type": rows(by_type, [t for t, _ in TYPES]),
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
            return self.reply({"lines": LINES, "types": [t for t, _ in TYPES], "heads": HEADS,
                               "username": name, "role": role, "now": now,
                               "users": [r["username"] for r in db.execute("SELECT username FROM users ORDER BY username")]})
        if method == "POST" and p == "logout":
            db.execute("DELETE FROM sessions WHERE token=?", (self.headers["Authorization"][7:],))
            db.commit()
            return self.reply({"ok": True})
        if method == "GET" and p == "machines":
            return self.reply({"now": now, "machines": machine_list(db)})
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
            db.execute("INSERT INTO events(machine_id,line,type,\"no\",status,requested_by,requested_ts) VALUES(?,?,?,?,?,?,?)",
                       (m["id"], m["line"], m["type"], m["no"], "requested", name, now))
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
                db.execute("INSERT INTO events(machine_id,line,type,\"no\",status,owner,start_ts) VALUES(?,?,?,?,?,?,?)",
                           (m["id"], m["line"], m["type"], m["no"], "stopped", owner, now))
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

        if method == "POST" and p == "password":
            b = self.body()
            new = str(b.get("new", ""))
            if len(new) < 6:
                return self.reply({"error": "New password must be at least 6 characters"}, 400)
            target = name
            if role == "admin" and b.get("username"):
                target = str(b["username"]).strip().lower()
            row = db.execute("SELECT * FROM users WHERE username=?", (target,)).fetchone()
            if not row:
                return self.reply({"error": "Account not found"}, 404)
            if target == name and hash_pw(str(b.get("old", "")), row["salt"]) != row["pw"]:
                return self.reply({"error": "Current password is wrong"}, 400)
            salt = secrets.token_hex(16)
            db.execute("UPDATE users SET salt=?, pw=? WHERE username=?", (salt, hash_pw(new, salt), target))
            db.commit()
            return self.reply({"ok": True})

        if method == "GET" and p == "history":
            rows = [dict(r) for r in db.execute("SELECT * FROM events ORDER BY COALESCE(start_ts, requested_ts) DESC")]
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
