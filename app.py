"""Leadon: personal cold-outreach tool: pick a country + industry, click Go.
Finds decision-makers on Apollo, has Claude write each one a short email,
sends them from your own mailbox over SMTP, capped per day and spaced out.
Replies land in your normal inbox; you take over from there.

Run:  python app.py      then open http://127.0.0.1:8000
"""
import json, os, random, smtplib, sqlite3, threading, time, urllib.request
from datetime import date, datetime
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import anthropic

HERE = Path(__file__).parent


def load_env(path=HERE / ".env"):
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                k = k.strip().removeprefix("export ").strip()  # accept shell-style `export KEY=value`
                os.environ.setdefault(k, v.strip().strip("\"'"))


load_env()
CFG = lambda k, d=None: os.environ.get(k, d)
DAILY_LIMIT = int(CFG("DAILY_LIMIT", "100"))
GAP_MIN, GAP_MAX = int(CFG("SEND_GAP_MIN_SECONDS", "90")), int(CFG("SEND_GAP_MAX_SECONDS", "300"))

# ---------- storage ----------
DB = sqlite3.connect(CFG("DB_PATH", str(HERE / "leadon.db")), check_same_thread=False)
DB.row_factory = sqlite3.Row
LOCK = threading.Lock()
DB.executescript("""
CREATE TABLE IF NOT EXISTS leads (
  email TEXT PRIMARY KEY, apollo_id TEXT, first_name TEXT, last_name TEXT, title TEXT,
  company TEXT, website TEXT, campaign TEXT, status TEXT, subject TEXT, body TEXT,
  sent_at TEXT, error TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS suppress (email TEXT PRIMARY KEY);
""")


def db(sql, args=()):
    with LOCK:
        cur = DB.execute(sql, args)
        DB.commit()
        return cur.fetchall()


def sent_today():
    return db("SELECT COUNT(*) c FROM leads WHERE status='sent' AND substr(sent_at,1,10)=?",
              (date.today().isoformat(),))[0]["c"]


def already_known(email, apollo_id):
    return bool(db("SELECT 1 FROM leads WHERE email=? OR apollo_id=? UNION SELECT 1 FROM suppress WHERE email=?",
                   (email or "", apollo_id or "", (email or "").lower())))


# ---------- Apollo ----------
def apollo(path, body):
    req = urllib.request.Request(
        "https://api.apollo.io/api/v1/" + path, data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", "Cache-Control": "no-cache",
                 "X-Api-Key": CFG("APOLLO_API_KEY", "")})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def find_leads(country, industry, titles, page):
    """One page of people (no emails yet; search costs 0 credits)."""
    body = {"organization_locations": [country], "page": page, "per_page": 25}
    if industry:
        body["organization_industries"] = [industry.lower()]  # Apollo industry names are lowercase
    if titles:
        body["person_titles"] = titles
    else:
        body["person_seniorities"] = ["owner", "founder", "c_suite"]
    return [p for p in apollo("mixed_people/api_search", body).get("people", []) if p.get("has_email")]


def reveal_emails(people):
    """Bulk-enrich up to 10 people; costs Apollo credits. Keeps verified emails only (protects your sender reputation)."""
    res = apollo("people/bulk_match", {"details": [{"id": p["id"]} for p in people[:10]],
                                       "reveal_personal_emails": False})
    return [m for m in (res.get("matches") or []) if m and m.get("email") and m.get("email_status") == "verified"]


# ---------- Claude ----------
CLAUDE = None
EMAIL_SCHEMA = {"type": "object", "properties": {"subject": {"type": "string"}, "body": {"type": "string"}},
                "required": ["subject", "body"], "additionalProperties": False}


def write_email(lead, offer):
    global CLAUDE
    CLAUDE = CLAUDE or anthropic.Anthropic()
    org = lead.get("organization") or {}
    facts = {k: v for k, v in {
        "first_name": lead.get("first_name"), "title": lead.get("title"), "company": org.get("name"),
        "website": org.get("website_url"), "industry": org.get("industry"),
        "company_description": (org.get("short_description") or "")[:1200],
        "city": lead.get("city"), "country": lead.get("country")}.items() if v}
    system = (
        f"You write first-touch B2B cold emails on behalf of {CFG('FROM_NAME')} ({CFG('FROM_EMAIL')}).\n"
        f"What they offer:\n{offer}\n\n"
        "Rules: plain text, 50-110 words, no links, no images, no emojis, no hype words. "
        "Open with something specific about the recipient's company (from the facts given; never invent facts). "
        "Connect it to one concrete problem the offer solves. End with one low-effort question. "
        "Sign off with the sender's first name only. Subject: 2-6 words, lowercase, no clickbait. "
        "Do not add an unsubscribe line; it is appended automatically.")
    r = CLAUDE.beta.messages.create(
        model="claude-opus-5-5", max_tokens=16000,
        betas=["server-side-fallback-2026-07-01"], fallbacks="default",
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": EMAIL_SCHEMA}},
        system=system,
        messages=[{"role": "user", "content": "Recipient facts:\n" + json.dumps(facts, ensure_ascii=False)}])
    if r.stop_reason in ("refusal", "max_tokens"):
        raise RuntimeError(f"Claude stopped: {r.stop_reason}")
    out = json.loads(next(b.text for b in r.content if b.type == "text"))
    return out["subject"].strip(), out["body"].strip()


# ---------- sending ----------
def footer():
    lines = ["", "--", "Not relevant? Just reply \"no thanks\" and I won't email you again."]
    if CFG("POSTAL_ADDRESS"):
        lines.append(CFG("POSTAL_ADDRESS"))  # CAN-SPAM requires a physical address
    return "\n".join(lines)


def send_email(to, subject, body):
    msg = EmailMessage()
    msg["From"] = formataddr((CFG("FROM_NAME", ""), CFG("FROM_EMAIL")))
    msg["To"], msg["Subject"] = to, subject
    msg["Message-ID"] = make_msgid(domain=CFG("FROM_EMAIL", "x@local").split("@")[1])
    msg["List-Unsubscribe"] = f"<mailto:{CFG('FROM_EMAIL')}?subject=unsubscribe>"
    msg.set_content(body + "\n" + footer())
    host, port = CFG("SMTP_HOST"), int(CFG("SMTP_PORT", "587"))
    cls = smtplib.SMTP_SSL if port == 465 else smtplib.SMTP
    with cls(host, port, timeout=60) as s:
        if port != 465 and CFG("SMTP_STARTTLS", "1") == "1":
            s.starttls()
        if CFG("SMTP_USER"):
            s.login(CFG("SMTP_USER"), CFG("SMTP_PASSWORD"))
        s.send_message(msg)


# ---------- the run ----------
STATE = {"running": False, "stop": False, "log": [], "campaign": None, "previews": []}


def log(text):
    STATE["log"].append(f"{datetime.now():%H:%M:%S}  {text}")
    del STATE["log"][:-300]


def run(country, industry, titles, offer, target, preview, sleep=time.sleep):
    campaign = f"{country} / {industry or 'any'} / {datetime.now():%Y-%m-%d %H:%M}"
    STATE.update(running=True, stop=False, campaign=campaign)
    if preview:
        STATE["previews"] = []
    done, page = 0, 1
    try:
        while done < target and not STATE["stop"]:
            if not preview and sent_today() >= DAILY_LIMIT:
                log(f"Daily limit of {DAILY_LIMIT} reached. Click Go again tomorrow to continue.")
                break
            people = [p for p in find_leads(country, industry, titles, page) if not already_known(None, p["id"])]
            if not people and page > 1:
                log("No more new leads for these filters.")
                break
            page += 1
            while people and done < target and not STATE["stop"]:
                # reveal only what this run still needs: each revealed email costs an Apollo credit
                batch, people = people[:min(10, target - done)], people[min(10, target - done):]
                for lead in reveal_emails(batch):
                    if done >= target or STATE["stop"]:
                        break
                    email = lead["email"].lower()
                    if already_known(email, lead.get("id")):
                        continue
                    org = (lead.get("organization") or {})
                    who = f"{lead.get('first_name')} {lead.get('last_name')} ({lead.get('title')}, {org.get('name')})"
                    try:
                        subject, body = write_email(lead, offer)
                    except Exception as e:
                        log(f"Skipped {who}: could not write email ({e})")
                        continue
                    done += 1
                    if preview:  # kept in memory only, so previewing never blocks a later real send
                        STATE["previews"].append({"to": f"{who} <{email}>", "subject": subject, "body": body + "\n" + footer()})
                        log(f"Drafted for {who} <{email}>")
                        continue
                    if sent_today() >= DAILY_LIMIT:
                        log(f"Daily limit of {DAILY_LIMIT} reached.")
                        return
                    status, err, sent_at = "sent", None, datetime.now().isoformat(timespec="seconds")
                    try:
                        send_email(email, subject, body)
                        log(f"Sent to {who} <{email}>")
                    except Exception as e:
                        status, err, sent_at = "failed", str(e), None
                        log(f"FAILED {who} <{email}>: {e}")
                    # stored even when failed, so a lead is never emailed twice
                    db("INSERT OR REPLACE INTO leads(email,apollo_id,first_name,last_name,title,company,website,"
                       "campaign,status,subject,body,sent_at,error) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (email, lead.get("id"), lead.get("first_name"), lead.get("last_name"), lead.get("title"),
                        org.get("name"), org.get("website_url"), campaign, status, subject, body, sent_at, err))
                    if not preview and done < target:
                        sleep(random.uniform(GAP_MIN, GAP_MAX))  # spread sends out like a human would
    except Exception as e:
        log(f"Stopped on error: {e}")
    finally:
        STATE["running"] = False
        log(f"Finished: {done} {'previewed' if preview else 'processed'}. Sent today: {sent_today()}/{DAILY_LIMIT}.")


# ---------- web ----------
class Handler(BaseHTTPRequestHandler):
    def _json(self, obj, code=200):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/":
            data = (HERE / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(data)
        elif self.path == "/api/status":
            rows = db("SELECT email,first_name,last_name,title,company,status,subject,body,sent_at,error "
                      "FROM leads ORDER BY created_at DESC LIMIT 200")
            self._json({"running": STATE["running"], "log": STATE["log"][-80:], "sent_today": sent_today(),
                        "daily_limit": DAILY_LIMIT, "previews": STATE["previews"], "leads": [dict(r) for r in rows],
                        "configured": {k: bool(CFG(k)) for k in
                                       ("APOLLO_API_KEY", "SMTP_HOST", "FROM_EMAIL", "POSTAL_ADDRESS")}})
        else:
            self.send_error(404)

    def do_POST(self):
        # only accept requests from this page, so another website can't trigger sends
        if self.headers.get("Origin") not in (None, f"http://localhost:{PORT}", f"http://127.0.0.1:{PORT}"):
            return self.send_error(403)
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if self.path in ("/api/go", "/api/preview"):
            if STATE["running"]:
                return self._json({"error": "Already running"}, 409)
            country, offer = (body.get("country") or "").strip(), (body.get("offer") or "").strip()
            if not country or not offer:
                return self._json({"error": "Country and offer are required"}, 400)
            preview = self.path == "/api/preview"
            titles = [t.strip() for t in (body.get("titles") or "").split(",") if t.strip()]
            target = 3 if preview else max(1, min(int(body.get("count") or DAILY_LIMIT), DAILY_LIMIT))
            threading.Thread(target=run, daemon=True, args=(country, (body.get("industry") or "").strip(),
                                                             titles, offer, target, preview)).start()
            self._json({"ok": True})
        elif self.path == "/api/stop":
            STATE["stop"] = True
            self._json({"ok": True})
        elif self.path == "/api/suppress":
            emails = [e.strip().lower() for e in (body.get("emails") or "").replace(",", "\n").splitlines() if "@" in e]
            for e in emails:
                db("INSERT OR IGNORE INTO suppress(email) VALUES(?)", (e,))
            self._json({"ok": True, "added": len(emails)})
        else:
            self.send_error(404)


PORT = int(CFG("PORT", "8000"))
if __name__ == "__main__":
    print(f"Open http://127.0.0.1:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
