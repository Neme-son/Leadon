# Leadon

Pick a country and industry, click **Go**. The app finds decision-makers on Apollo,
has Claude write each one a short personal email, and sends them from your own
mailbox, spaced a few minutes apart, up to your daily limit. Replies come to your
normal inbox and you take it from there.

## Setup (once)

1. Install Python 3.10+ and the one dependency:
   `python -m pip install anthropic`
2. Copy `.env.example` to `.env` and fill it in (Apollo key, mailbox SMTP details, postal address).
3. Claude access: run `ant auth login` (or put `ANTHROPIC_API_KEY` in `.env`).
4. `python app.py`, then open http://127.0.0.1:8000

## Using it

1. Fill in country, industry (pick from the list; Apollo needs its exact names) and what you offer.
2. Click **Preview 3 emails** and read them. Adjust the offer text until they sound like you.
3. Click **Go**. Keep the app running; 100 emails take about 5 hours at the default pace.
4. When someone asks not to be contacted, add them under **Do-not-contact list**.

Nobody is ever emailed twice. Leads, emails and statuses are kept in `leadon.db`.

## Before your first real send

- **Set up the domain**: SPF, DKIM and DMARC records at your mailbox provider. Without them most emails land in spam.
- **Use a separate domain** (e.g. `getyourbrand.com`), not your main one, so a ban doesn't hit your main email.
- **Ramp up**: a brand-new mailbox sending 100 cold emails on day one is very likely to be blocked.
  Set `DAILY_LIMIT=20` and raise it by about 10 a week. For 100/day, use 3 mailboxes of about 35 each.

## Costs

- Apollo: search is free; each revealed email costs 1 credit.
- Claude: roughly 1 cent per email.

Self-check (fake services, sends nothing): `python test_app.py`
