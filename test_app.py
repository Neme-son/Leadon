"""Self-check with fake Apollo, Claude and SMTP. Run: python test_app.py  (sends nothing, spends nothing)"""
import os, tempfile

os.environ.update(DB_PATH=os.path.join(tempfile.mkdtemp(), "t.db"), DAILY_LIMIT="5",
                  FROM_EMAIL="me@mydomain.com", FROM_NAME="Jay", SMTP_HOST="smtp.test", POSTAL_ADDRESS="1 Test St")
import app

envfile = app.Path(tempfile.mkdtemp()) / ".env"
envfile.write_text('export T_A="one"\nT_B = two\n# T_C=no\n')
app.load_env(envfile)
assert os.environ["T_A"] == "one" and os.environ["T_B"] == "two" and "T_C" not in os.environ

people = [{"id": f"p{i}", "has_email": True} for i in range(8)]
app.find_leads = lambda c, ind, t, page: people if page == 1 else []
revealed = []
app.reveal_emails = lambda ps: revealed.extend(ps) or [{"id": p["id"], "email": f"{p['id']}@Client.com", "email_status": "verified",
                                 "first_name": "A", "last_name": p["id"], "organization": {"name": "Co"}} for p in ps]
app.write_email = lambda lead, offer: ("hi", f"Hello {lead['last_name']}")
outbox = []


class FakeSMTP:
    def __init__(self, *a, **k): pass
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def starttls(self): pass
    def login(self, u, p): pass
    def send_message(self, m):
        if m["To"] == "p3@client.com":
            raise OSError("mailbox full")
        outbox.append(m)


app.smtplib.SMTP = FakeSMTP
app.db("INSERT INTO suppress VALUES('p1@client.com')")

# preview: drafts only, nothing sent or stored
app.run("uk", "retail", [], "offer", 3, preview=True, sleep=lambda s: None)
assert len(app.STATE["previews"]) == 3 and not outbox and app.sent_today() == 0
# a 3-email preview pays for 3 drafted + 1 suppressed (p1, only known after reveal), not 10
assert len(revealed) == 4, len(revealed)

# real run: daily cap of 5 stops it; suppressed p1 skipped; failed p3 recorded, not retried
app.run("uk", "retail", [], "offer", 100, preview=False, sleep=lambda s: None)
rows = {r["email"]: r["status"] for r in app.db("SELECT email,status FROM leads")}
assert "p1@client.com" not in rows, rows
assert rows["p3@client.com"] == "failed", rows
assert app.sent_today() == 5 and len(outbox) == 5, (app.sent_today(), rows)
m = outbox[0]
assert m["From"] == "Jay <me@mydomain.com>" and m["List-Unsubscribe"] and "1 Test St" in m.get_content()

# second run same day: cap already hit, sends nothing
app.run("uk", "retail", [], "offer", 100, preview=False, sleep=lambda s: None)
assert len(outbox) == 5

# next day: never re-emails anyone already contacted
app.db("UPDATE leads SET sent_at='2000-01-01T00:00:00'")
app.run("uk", "retail", [], "offer", 100, preview=False, sleep=lambda s: None)
assert len({x["To"] for x in outbox}) == len(outbox) == 6, [x["To"] for x in outbox]
print("all checks passed")
