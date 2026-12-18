#!/usr/bin/env python3
"""Line downtime tracker - backend.

Local run:  python3 app.py     (uses the SQLite file downtime.db, no extra packages)
Online run: set DATABASE_URL to a Postgres connection string (e.g. from Neon) and
            install requirements.txt. The data then lives in Postgres and survives
            every restart and redeploy.
"""
import hashlib, io, json, os, re, secrets, socket, sqlite3, time
from datetime import datetime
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
    # Roles must be admin / me / operator (older starts saved Admin / ME / OP, which no page accepts).
    for bad, good in (("Admin", "admin"), ("ME", "me"), ("OP", "operator")):
        db.execute("UPDATE users SET role=? WHERE role=?", (good, bad))
        db.execute("UPDATE sessions SET role=? WHERE role=?", (good, bad))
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
    if not re.fullmatch(r"[A-Z0-9_-]{1,20}", code):
        return None, "Short code: letters and numbers only, up to 20 characters"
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

    items = period_events(db, start, end, now)
    top_loss = [{"id": i["id"], "line": i["line"], "type": i["type"], "code": i.get("code") or "", "owner": i.get("owner") or "",
                 "head": i.get("head") or "", "root_cause": i.get("root_cause") or "", "action": i.get("action") or "",
                 "start_ts": i["start_ts"], "end_ts": i["end_ts"], "seconds": i["counted"], "full": i["full"],
                 "status": i["status"]} for i in sorted(items, key=lambda i: -i["counted"])[:10] if i["counted"]]
    top_causes = group_losses(items, lambda i: norm_text(i["root_cause"]))[:8]
    stopped_now = [{"line": m["line"], "type": m["type"], "owner": m["event"]["owner"],
                    "start_ts": m["event"]["start_ts"]} for m in ms if m["status"] == "stopped"]
    return {"now": now, "period": {"from": start, "to": end}, "counts": counts,
            "total": {"events": len(spans), "seconds": total_s},
            "mttr": (repair // repair_n) if repair_n else 0,
            "by_line": rows(by_line, lines), "by_type": rows(by_type, types),
            "by_head": rows(by_head), "top_machines": rows(by_machine, top=5),
            "top_loss": top_loss, "top_causes": top_causes,
            "by_day": by_day, "stopped_now": stopped_now}


# ---------------------------------------------------------------- loss time reports
def qnum(q, key, default):
    try:
        return int(float(q.get(key, [default])[0]))
    except (TypeError, ValueError):
        return default


def period_events(db, start, end, now=None):
    """Every stop (open or fixed) that overlaps the period. "counted" is the downtime inside the period."""
    now = now or int(time.time())
    out = []
    for r in db.execute("SELECT e.*, m.code AS code FROM events e LEFT JOIN machines m ON m.id=e.machine_id "
                        "WHERE e.status IN ('stopped','closed') AND e.start_ts<? AND COALESCE(e.end_ts,?)>? "
                        "ORDER BY e.start_ts", (end, now, start)).fetchall():
        r = dict(r)
        r.pop("no", None)
        r["full"] = max(0, (r["end_ts"] or now) - r["start_ts"])
        r["counted"] = max(0, min(r["end_ts"] or now, end) - max(r["start_ts"], start))
        out.append(r)
    return out


def norm_text(t):
    return re.sub(r"\s+", " ", str(t or "")).strip().lower()


def group_losses(items, keyf):
    """Group stops (same machine and same root cause, or just the same root cause) and rank by downtime.
    The head and action shown for a group come from its longest stop."""
    g = {}
    for it in items:
        x = g.setdefault(keyf(it), {"seconds": 0, "count": 0, "lines": {}, "machines": {}, "longest": it})
        x["seconds"] += it["counted"]
        x["count"] += 1
        x["lines"][it["line"]] = x["lines"].get(it["line"], 0) + it["counted"]
        mk = f'{it["line"]} - {it["type"]}'
        x["machines"][mk] = x["machines"].get(mk, 0) + it["counted"]
        if it["counted"] > x["longest"]["counted"]:
            x["longest"] = it
    rows = []
    for x in g.values():
        lg = x["longest"]
        rows.append({"line": lg["line"], "type": lg["type"], "root_cause": lg.get("root_cause") or "",
                     "head": lg.get("head") or "", "action": lg.get("action") or "",
                     "seconds": x["seconds"], "count": x["count"], "lines": x["lines"],
                     "machines": sorted(x["machines"].items(), key=lambda kv: -kv[1])})
    rows.sort(key=lambda r: -r["seconds"])
    return rows


def hm_text(sec):
    m = round(sec / 60)
    return f"{m // 60} h {m % 60:02d} min" if m >= 60 else f"{m} min"


def local_dt(t):
    return datetime.fromtimestamp(t) if t else None


def period_label(start, end):
    if start <= 0:
        return "All time"
    a, b = datetime.fromtimestamp(start), datetime.fromtimestamp(max(start, end - 1))
    return a.strftime("%d/%m/%Y") if a.date() == b.date() else f'{a.strftime("%d/%m/%Y")} to {b.strftime("%d/%m/%Y")}'


def build_xlsx(items, lines, start, end, now):
    """Excel file: loss time logs, summary by line (with a chart), top loss and how it was solved per line."""
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, Reference
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    navy = PatternFill("solid", fgColor="0C2D4D")
    head_font = Font(bold=True, color="FFFFFF")
    thin = Side(style="thin", color="C9D0D7")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)

    def header(ws, row, names, widths):
        for i, (n, w) in enumerate(zip(names, widths), 1):
            c = ws.cell(row=row, column=i, value=n)
            c.fill, c.font, c.border = navy, head_font, box
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            ws.column_dimensions[get_column_letter(i)].width = w
        ws.row_dimensions[row].height = 32

    def body(cell, wrap=False, fmt=None, center=False):
        cell.border = box
        cell.alignment = Alignment(vertical="top", wrap_text=wrap, horizontal="center" if center else None)
        if fmt:
            cell.number_format = fmt

    wb = Workbook()
    ws = wb.active
    ws.title = "Loss time logs"
    cols = ["No.", "Line", "Machine", "Code", "Owner", "Requested by", "Stopped at", "Fixed at",
            "Downtime (hh:mm:ss)", "Downtime (min)", "Counted in period (min)", "Problem head", "Root cause", "Action", "Status"]
    header(ws, 1, cols, [6, 8, 24, 13, 14, 14, 17, 17, 14, 12, 14, 24, 42, 42, 16])
    for n, it in enumerate(items, 1):
        row = [n, it["line"], it["type"], it.get("code") or "", it.get("owner") or "", it.get("requested_by") or "",
               local_dt(it["start_ts"]), local_dt(it["end_ts"]) if it["end_ts"] else "Not fixed yet",
               it["full"] / 86400, round(it["full"] / 60, 1), round(it["counted"] / 60, 1),
               it.get("head") or "", it.get("root_cause") or "", it.get("action") or "",
               "Fixed" if it["status"] == "closed" else "Still stopped"]
        ws.append(row)
        r = ws.max_row
        for c in range(1, len(cols) + 1):
            cell = ws.cell(row=r, column=c)
            fmt = "dd/mm/yyyy hh:mm" if c in (7, 8) and not isinstance(cell.value, str) else "[h]:mm:ss" if c == 9 else "0.0" if c in (10, 11) else None
            body(cell, wrap=c in (3, 12, 13, 14), fmt=fmt, center=c in (1, 2, 7, 8, 9, 10, 11, 15))
    ws.freeze_panes = "A2"
    if items:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{len(items) + 1}"

    # Summary by line
    sm = wb.create_sheet("Summary by line")
    sm["A1"], sm["A2"] = "Machine downtime summary by line", f"Period: {period_label(start, end)}"
    sm["A1"].font, sm["A2"].font = Font(bold=True, size=14, color="0C2D4D"), Font(color="5B6671")
    header(sm, 4, ["Line", "Stops", "Downtime (min)", "Downtime (hours)", "Share of total", "Average repair (min)"], [12, 10, 16, 16, 14, 20])
    names = list(lines)
    for it in items:
        if it["line"] not in names:
            names.append(it["line"])
    total = sum(it["counted"] for it in items) or 0
    first = 5
    for ln in names:
        mine = [i for i in items if i["line"] == ln]
        sec = sum(i["counted"] for i in mine)
        fixed = [i["full"] for i in mine if i["status"] == "closed"]
        sm.append([ln, len(mine), round(sec / 60, 1), round(sec / 3600, 2), (sec / total) if total else 0,
                   round(sum(fixed) / len(fixed) / 60, 1) if fixed else ""])
        for c in range(1, 7):
            body(sm.cell(row=sm.max_row, column=c), fmt="0.0%" if c == 5 else "0.0" if c in (3, 6) else "0.00" if c == 4 else None, center=c > 1)
    last = sm.max_row
    sm.append(["Total", len(items), round(total / 60, 1), round(total / 3600, 2), 1 if total else 0, ""])
    for c in range(1, 7):
        cell = sm.cell(row=sm.max_row, column=c)
        body(cell, fmt="0.0%" if c == 5 else "0.0" if c == 3 else "0.00" if c == 4 else None, center=c > 1)
        cell.font = Font(bold=True)
    if names and total:
        ch = BarChart()
        ch.type, ch.title, ch.style = "col", "Downtime by line (min)", 10
        ch.y_axis.title, ch.legend = "minutes", None
        ch.add_data(Reference(sm, min_col=3, min_row=4, max_row=last), titles_from_data=True)
        ch.set_categories(Reference(sm, min_col=1, min_row=first, max_row=last))
        ch.height, ch.width = 8, 16
        sm.add_chart(ch, "H4")

    # Top loss and how it was solved, per line
    tp = wb.create_sheet("Top loss per line")
    tp["A1"], tp["A2"] = "Top loss time per line and how it was solved", f"Period: {period_label(start, end)}. Same machine and same root cause are added together."
    tp["A1"].font, tp["A2"].font = Font(bold=True, size=14, color="0C2D4D"), Font(color="5B6671")
    header(tp, 4, ["Line", "Rank", "Machine", "Problem head", "Root cause", "How it was solved (action)", "Stops", "Downtime (min)", "Downtime (hh:mm:ss)"],
           [9, 7, 24, 24, 42, 46, 8, 14, 16])
    for ln in names:
        rows = group_losses([i for i in items if i["line"] == ln], lambda i: (i["type"], norm_text(i["root_cause"])))[:5]
        for rank, g in enumerate(rows, 1):
            tp.append([ln, rank, g["type"], g["head"], g["root_cause"] or "(not recorded yet)", g["action"] or "(not recorded yet)",
                       g["count"], round(g["seconds"] / 60, 1), g["seconds"] / 86400])
            for c in range(1, 10):
                body(tp.cell(row=tp.max_row, column=c), wrap=c in (3, 4, 5, 6), fmt="0.0" if c == 8 else "[h]:mm:ss" if c == 9 else None, center=c in (1, 2, 7, 8, 9))
    tp.freeze_panes = "A5"
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def build_pptx(items, lines, start, end, now):
    """PowerPoint file (16:9, formal navy design): cover, summary, downtime by line, per-day trend,
    one slide per line with its top loss time and how it was solved, and the top root causes."""
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData
    from pptx.dml.color import RGBColor
    from pptx.enum.chart import XL_CHART_TYPE, XL_LABEL_POSITION
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
    from pptx.oxml.ns import qn
    from pptx.util import Inches, Pt

    def rgb(h):
        return RGBColor.from_string(h)

    NAVY, STEEL, AMBER = rgb("0B2545"), rgb("2F5D8C"), rgb("D9822B")
    INK, MUTE, RULE, PALE, WHITE = rgb("1B2733"), rgb("6B7785"), rgb("D5DBE3"), rgb("F3F6FA"), rgb("FFFFFF")
    SOFT = rgb("C9D6E8")
    FONT = "Calibri"
    prs = Presentation()
    prs.slide_width, prs.slide_height = Inches(13.333), Inches(7.5)
    blank = prs.slide_layouts[6]
    label = period_label(start, end)
    NR = "(not recorded yet)"
    count = [0]

    def clip(t, n):
        t = re.sub(r"\s+", " ", str(t or "")).strip()
        return t if len(t) <= n else t[:n - 1].rstrip() + "..."

    def rect(sl, x, y, w, h, fill, shape=MSO_SHAPE.RECTANGLE):
        r = sl.shapes.add_shape(shape, Inches(x), Inches(y), Inches(w), Inches(h))
        r.fill.solid()
        r.fill.fore_color.rgb = fill
        r.line.fill.background()
        r.shadow.inherit = False
        style = r._element.find(qn("p:style"))  # the theme style adds a shadow: switch it off
        if style is not None:
            style.find(qn("a:effectRef")).set("idx", "0")
        return r

    def text(sl, x, y, w, h, value, size=14, bold=False, color=INK, align=None, anchor=MSO_ANCHOR.TOP):
        tb = sl.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
        tf = tb.text_frame
        tf.word_wrap = True
        tf.vertical_anchor = anchor
        tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = 0
        for i, line in enumerate(str(value).split("\n")):
            p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
            p.text = line
            if align:
                p.alignment = align
            for r in p.runs:
                r.font.size, r.font.bold, r.font.color.rgb, r.font.name = Pt(size), bold, color, FONT
        return tb

    def page(kicker, title, sub=""):
        count[0] += 1
        sl = prs.slides.add_slide(blank)
        rect(sl, 0, 0, 13.333, 0.12, NAVY)
        text(sl, 0.6, 0.42, 9, 0.3, kicker.upper(), 12, True, AMBER)
        text(sl, 0.6, 0.72, 12.1, 0.6, title, 30, True, NAVY)
        if sub:
            text(sl, 0.6, 1.37, 12.1, 0.4, sub, 16, False, MUTE)
        rect(sl, 0.6, 7.0, 12.13, 0.012, RULE)
        text(sl, 0.6, 7.08, 9, 0.25, f"Machine downtime report  |  {label}", 10, False, MUTE)
        text(sl, 11.7, 7.08, 1.03, 0.25, str(count[0] + 1), 10, False, MUTE, PP_ALIGN.RIGHT)
        return sl

    def badge(sl, x, y, n, d=0.42):
        o = rect(sl, x, y, d, d, NAVY, MSO_SHAPE.OVAL)
        tf = o.text_frame
        tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = 0
        tf.vertical_anchor = MSO_ANCHOR.MIDDLE
        p = tf.paragraphs[0]
        p.text = str(n)
        p.alignment = PP_ALIGN.CENTER
        for r in p.runs:
            r.font.size, r.font.bold, r.font.color.rgb, r.font.name = Pt(14), True, WHITE, FONT

    def heads(sl, y, cols):
        for x, w, name in cols:
            text(sl, x, y, w, 0.25, name.upper(), 11, True, MUTE)
        rect(sl, 0.6, y + 0.3, 12.13, 0.012, NAVY)

    def style_chart(ch, size=13):
        ch.has_legend, ch.has_title = False, False
        ch.value_axis.has_major_gridlines = False
        ch.value_axis.visible = False
        ch.category_axis.tick_labels.font.size = Pt(size)
        ch.category_axis.tick_labels.font.color.rgb = INK
        ch.category_axis.format.line.color.rgb = RULE
        ch.category_axis.has_major_gridlines = False

    total = sum(i["counted"] for i in items)
    names = list(lines)
    for it in items:
        if it["line"] not in names:
            names.append(it["line"])
    per = {ln: [i for i in items if i["line"] == ln] for ln in names}
    secs = {ln: sum(i["counted"] for i in per[ln]) for ln in names}
    fixed = [i["full"] for i in items if i["status"] == "closed"]
    avg_repair = hm_text(sum(fixed) / len(fixed)) if fixed else "-"

    # cover
    sl = prs.slides.add_slide(blank)
    rect(sl, 0, 0, 13.333, 7.5, NAVY)
    rect(sl, 0.9, 2.2, 0.09, 2.3, AMBER)
    text(sl, 1.3, 2.1, 11, 1.0, "Machine Downtime Report", 48, True, WHITE)
    text(sl, 1.3, 3.2, 11, 0.6, "Top loss time of each line and how the problems were solved", 22, False, SOFT)
    text(sl, 1.3, 4.1, 11, 0.5, f"Period: {label}", 20, True, WHITE)
    text(sl, 1.3, 6.7, 11, 0.3, f"Generated {datetime.fromtimestamp(now):%d/%m/%Y %H:%M}  |  Machine downtime monitoring system", 12, False, SOFT)

    if not items:
        sl = page("Summary", "No downtime recorded")
        text(sl, 0.6, 2.4, 12, 0.8, "There are no machine stops in this period.", 24, False, INK)
        out = io.BytesIO()
        prs.save(out)
        return out.getvalue()

    ranked = sorted((ln for ln in names if secs[ln]), key=lambda ln: -secs[ln])
    causes = group_losses(items, lambda i: norm_text(i["root_cause"]))
    machines = group_losses(items, lambda i: (i["line"], i["type"]))
    top_line, top_cause, top_machine = ranked[0], causes[0], machines[0]

    # summary
    sl = page("Summary", "Downtime at a glance", f"{label}")
    cards = [(hm_text(total), "Total downtime"), (str(len(items)), "Stops"), (avg_repair, "Average repair time"), (f"Line {top_line}", "Highest loss time")]
    for k, (val, lab) in enumerate(cards):
        x = 0.6 + k * 3.07
        rect(sl, x, 2.0, 2.9, 1.5, PALE)
        rect(sl, x, 2.0, 0.07, 1.5, AMBER if k == 3 else STEEL)
        text(sl, x + 0.3, 2.2, 2.5, 0.7, val, 32, True, NAVY)
        text(sl, x + 0.3, 2.95, 2.5, 0.35, lab, 14, False, MUTE)
    text(sl, 0.6, 3.95, 12, 0.35, "KEY FINDINGS", 12, True, AMBER)
    finds = [
        f"Line {top_line} lost the most time: {hm_text(secs[top_line])}, {secs[top_line] / total * 100:.0f}% of all downtime.",
        f"Top root cause: {clip(top_cause['root_cause'], 90) or NR}, {hm_text(top_cause['seconds'])} in {top_cause['count']} stop{'s' if top_cause['count'] != 1 else ''}.",
        f"Biggest single machine loss: Line {top_machine['line']}, {top_machine['type']}, {hm_text(top_machine['seconds'])}.",
    ]
    for k, f in enumerate(finds):
        y = 4.4 + k * 0.78
        rect(sl, 0.6, y + 0.1, 0.12, 0.12, AMBER)
        text(sl, 0.95, y, 11.7, 0.7, f, 18, False, INK)

    # downtime by line
    sl = page("Overview", "Downtime by line", f"Total {hm_text(total)} in {len(items)} stops")
    cd = CategoryChartData()
    cd.categories = [f"Line {ln}" for ln in ranked]
    cd.add_series("Downtime (hours)", [round(secs[ln] / 3600, 2) for ln in ranked])
    gf = sl.shapes.add_chart(XL_CHART_TYPE.BAR_CLUSTERED, Inches(0.6), Inches(1.95), Inches(8.2), Inches(4.9), cd)
    ch = gf.chart
    style_chart(ch, 14)
    ch.category_axis.reverse_order = True
    pl = ch.plots[0]
    pl.gap_width = 55
    pl.has_data_labels = True
    pl.data_labels.number_format, pl.data_labels.number_format_is_linked = '0.0" h"', False
    pl.data_labels.font.size, pl.data_labels.font.bold = Pt(14), True
    pl.data_labels.font.color.rgb = NAVY
    pl.data_labels.position = XL_LABEL_POSITION.OUTSIDE_END
    for i in range(len(ranked)):
        pt = pl.series[0].points[i]
        pt.format.fill.solid()
        pt.format.fill.fore_color.rgb = AMBER if i == 0 else STEEL
    rect(sl, 9.3, 1.95, 3.43, 2.6, PALE)
    rect(sl, 9.3, 1.95, 0.07, 2.6, AMBER)
    text(sl, 9.65, 2.15, 2.9, 0.3, "HIGHEST LOSS TIME", 12, True, AMBER)
    text(sl, 9.65, 2.5, 2.9, 0.7, f"Line {top_line}", 34, True, NAVY)
    text(sl, 9.65, 3.3, 2.9, 0.4, hm_text(secs[top_line]), 20, True, INK)
    text(sl, 9.65, 3.75, 2.9, 0.4, f"{secs[top_line] / total * 100:.0f}% of the total", 15, False, MUTE)
    quiet = [ln for ln in names if not secs[ln]]
    if quiet:
        text(sl, 9.3, 4.9, 3.43, 1.2, f"No downtime\n{', '.join(quiet)}", 15, False, MUTE)

    # per-day trend
    first = day_start(start if start > 0 else min(i["start_ts"] for i in items))
    days, d0 = [], first
    while d0 < end and len(days) <= 62:
        d1 = day_start(d0, 1)
        days.append((d0, sum(max(0, min(i["start_ts"] + i["full"], d1, end) - max(i["start_ts"], d0, start)) for i in items)))
        d0 = d1
    if 2 <= len(days) <= 62:
        peak = max(days, key=lambda x: x[1])
        sl = page("Trend", "Downtime per day", f"Highest: {hm_text(peak[1])} on {datetime.fromtimestamp(peak[0]):%d/%m/%Y}")
        cd = CategoryChartData()
        cd.categories = [f"{datetime.fromtimestamp(t):%d/%m}" for t, _ in days]
        cd.add_series("Downtime (hours)", [round(v / 3600, 2) for _, v in days])
        gf = sl.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(0.6), Inches(1.95), Inches(12.1), Inches(4.9), cd)
        ch = gf.chart
        style_chart(ch, 12)
        pl = ch.plots[0]
        pl.gap_width = 45
        pl.has_data_labels = len(days) <= 16
        if pl.has_data_labels:
            pl.data_labels.number_format, pl.data_labels.number_format_is_linked = '0.0', False
            pl.data_labels.font.size = Pt(12)
            pl.data_labels.position = XL_LABEL_POSITION.OUTSIDE_END
        for i, (t, v) in enumerate(days):
            pt = pl.series[0].points[i]
            pt.format.fill.solid()
            pt.format.fill.fore_color.rgb = AMBER if (t, v) == peak else STEEL
        if len(days) > 12:  # show every few dates only
            skip = ch.category_axis._element.makeelement(qn("c:tickLblSkip"), {"val": str(max(2, len(days) // 12))})
            ch.category_axis._element.append(skip)

    # one slide per line
    for ln in ranked:
        groups = group_losses(per[ln], lambda i: (i["type"], norm_text(i["root_cause"])))
        n_stops = len(per[ln])
        more = f"  |  top 5 of {len(groups)} causes" if len(groups) > 5 else ""
        sl = page("Line performance", f"Line {ln}: top loss time",
                  f"{hm_text(secs[ln])}  |  {n_stops} stop{'s' if n_stops != 1 else ''}  |  {secs[ln] / total * 100:.0f}% of all downtime{more}")
        heads(sl, 1.95, [(1.2, 3.0, "Machine and downtime"), (4.6, 4.0, "Root cause"), (8.85, 3.85, "How it was solved")])
        top5 = groups[:5]
        mx = max(g["seconds"] for g in top5) or 1
        for k, g in enumerate(top5):
            y = 2.42 + k * 0.9
            badge(sl, 0.6, y + 0.04, k + 1)
            text(sl, 1.2, y, 3.1, 0.3, clip(g["type"], 28), 15, True, NAVY)
            text(sl, 1.2, y + 0.3, 3.1, 0.25, f"{hm_text(g['seconds'])}  |  {g['count']} stop{'s' if g['count'] != 1 else ''}", 12, False, MUTE)
            rect(sl, 1.2, y + 0.62, 3.0, 0.07, PALE)
            rect(sl, 1.2, y + 0.62, max(0.08, 3.0 * g["seconds"] / mx), 0.07, AMBER if k == 0 else STEEL)
            text(sl, 4.6, y, 4.0, 0.75, clip(g["root_cause"], 100) or NR, 14, False, INK if g["root_cause"] else MUTE)
            text(sl, 8.85, y, 3.85, 0.75, clip(g["action"], 100) or NR, 14, False, INK if g["action"] else MUTE)
            if k < len(top5) - 1:
                rect(sl, 0.6, y + 0.82, 12.13, 0.008, RULE)

    # top root causes
    top = causes[:6]
    sl = page("Root causes", "Top root causes, all lines", "The same root cause is added together across machines and lines")
    heads(sl, 1.95, [(1.2, 4.3, "Root cause and lines"), (5.7, 4.3, "How it was solved"), (10.2, 2.5, "Downtime")])
    mx = max(g["seconds"] for g in top) or 1
    for k, g in enumerate(top):
        y = 2.42 + k * 0.74
        badge(sl, 0.6, y + 0.02, k + 1)
        text(sl, 1.2, y, 4.3, 0.3, clip(g["root_cause"], 60) or NR, 14, True, NAVY if g["root_cause"] else MUTE)
        text(sl, 1.2, y + 0.3, 4.3, 0.25, "Lines " + ", ".join(sorted(g["lines"], key=lambda x: -g["lines"][x])[:6]), 11, False, MUTE)
        text(sl, 5.7, y, 4.3, 0.6, clip(g["action"], 95) or NR, 13, False, INK if g["action"] else MUTE)
        text(sl, 10.2, y, 2.5, 0.3, f"{hm_text(g['seconds'])}", 14, True, INK)
        text(sl, 10.2, y + 0.3, 2.5, 0.25, f"{g['count']} stop{'s' if g['count'] != 1 else ''}", 11, False, MUTE)
        rect(sl, 10.2, y + 0.55, 2.4, 0.06, PALE)
        rect(sl, 10.2, y + 0.55, max(0.08, 2.4 * g["seconds"] / mx), 0.06, AMBER if k == 0 else STEEL)
        if k < len(top) - 1:
            rect(sl, 0.6, y + 0.68, 12.13, 0.008, RULE)
    out = io.BytesIO()
    prs.save(out)
    return out.getvalue()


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

    def reply_file(self, data, filename, ctype):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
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
        except ImportError as exc:
            self.reply({"error": f"This export needs a package that is not installed ({exc.name}). Add it to requirements.txt"}, 500)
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
                if not re.fullmatch(r"[A-Z0-9_-]{1,20}", c):
                    return None, "Short code: letters and numbers only, up to 20 characters"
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

        # Export: GET /api/export/xlsx or /api/export/pptx ?from=<epoch>&to=<epoch>&line=&type=&status=
        if method == "GET" and p in ("export/xlsx", "export/pptx"):
            q = self.query
            start, end = max(0, qnum(q, "from", 0)), min(qnum(q, "to", now), now)
            if end <= start:
                end = min(now, start + 86400)
            items = period_events(db, start, end, now)
            f_line, f_type, f_status = (q.get(k, [""])[0] for k in ("line", "type", "status"))
            items = [i for i in items if (not f_line or i["line"] == f_line) and (not f_type or i["type"] == f_type)
                     and (not f_status or i["status"] == f_status)]
            lines = get_lines(db)
            span = "all_time" if start <= 0 else f'{datetime.fromtimestamp(start):%Y-%m-%d}_to_{datetime.fromtimestamp(max(start, end - 1)):%Y-%m-%d}'
            if p == "export/xlsx":
                return self.reply_file(build_xlsx(items, lines, start, end, now), f"Loss_time_logs_{span}.xlsx",
                                       "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            return self.reply_file(build_pptx(items, lines, start, end, now), f"Top_loss_time_{span}.pptx",
                                   "application/vnd.openxmlformats-officedocument.presentationml.presentation")

        # Fill in or change head, root cause and action of a stop, also while the machine is still stopped
        # (long repairs): POST /api/notes {event_id, head, root_cause, action}
        if method == "POST" and p == "notes":
            if not need("me", "admin"):
                return
            b = self.body()
            e = db.execute("SELECT * FROM events WHERE id=? AND status IN ('stopped','closed')", (b.get("event_id"),)).fetchone()
            if not e:
                return self.reply({"error": "Record not found"}, 404)
            head, cause, action = (str(b.get(k, "")).strip() for k in ("head", "root_cause", "action"))
            if e["status"] == "closed" and not (head and cause and action):
                return self.reply({"error": "Select the problem head and fill in root cause and action"}, 400)
            if max(len(head), len(cause), len(action)) > 2000:
                return self.reply({"error": "Text is too long"}, 400)
            db.execute("UPDATE events SET head=?, root_cause=?, action=? WHERE id=?", (head, cause, action, e["id"]))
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
