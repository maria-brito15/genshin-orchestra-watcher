# Genshin Orchestra Watcher

Checks once a day for **official** Genshin Impact orchestral concerts anywhere in the world and emails you when one is
announced, when dates or venues are added, and when ticket information changes.

It runs entirely on GitHub Actions. No server, no computer left on.

> Independent personal project. Not affiliated with or endorsed by HoYoverse.

## How it decides that a concert is official

Wording, logos and search results are never proof: in December 2026 a listing with no visible authorization named
"HoYoverse" as the performer. Trust comes only from **where** something is published.

| Tier | Source | Example | Can trigger an alert |
|---|---|---|---|
| 1 | HoYoverse itself | news feeds, `act.hoyoverse.com` event pages | Yes |
| 2 | Registered concert site that HoYoverse has linked to, still showing its licence notice | `genshin-symphony.com` | Yes |
| 3 | A page linked directly from a tier 1 or 2 concert page | the ticket shop for one city | Yes |
| – | Everything else | listings, news articles, fan pages | **No** (`UNVERIFIED` or `REJECTED`) |

Every email lists the evidence for each event. Unconfirmed finds appear only in the run summary on GitHub, so you can judge
them yourself.

HoYoFair concerts are skipped by default, because HoYoverse presents HoYoFair as a fan-work programme. To be alerted about
them, delete the entry under `[exclusions]` in `config/sources.toml`.

## What is monitored

- The Genshin news feeds in nine languages (English, Japanese, Simplified and Traditional Chinese, Korean, Portuguese,
  Spanish, French, German) and HoYoLAB's official feeds. The 2024 tour appeared on HoYoLAB but not in the website feed, which is why both are read.
- HoYoverse event pages linked from those posts, including their dates, venues and partner links.
- The three known official concert sites.
- Optionally, the web in nine languages through the Tavily search API. This finds official pages the feeds do not mention.

## Set it up

You need a GitHub account and an email account that can send mail. Allow about 15 minutes.

### 1. Create the repository

Use a **private** repository. From this folder:

```bash
gh repo create genshin-orchestra-watcher --private --source=. --push
```

Without the `gh` tool: create an empty private repository on github.com, then run the two commands GitHub shows under
"push an existing repository".

### 2. Get an email password for the app

For Gmail: turn on 2-Step Verification, then create an **App Password** at <https://myaccount.google.com/apppasswords>.
Your normal password will not work. Other providers work too, as long as they offer SMTP with TLS on port 587 or 465.

### 3. Get a search key (optional, recommended)

Sign up at <https://app.tavily.com> and copy the API key. The free plan has 1,000 credits a month and needs no card. The
default settings use 14 a day, about 430 a month.

### 4. Add the secrets

In the repository: **Settings → Secrets and variables → Actions → New repository secret**.

| Secret | Required | Value |
|---|---|---|
| `EMAIL_HOST` | Yes | `smtp.gmail.com` for Gmail |
| `EMAIL_USER` | Yes | the sending account |
| `EMAIL_PASSWORD` | Yes | the App Password |
| `EMAIL_TO` | Yes | where alerts go; separate several with commas |
| `EMAIL_PORT` | No | `587` (default) or `465` |
| `EMAIL_FROM` | No | defaults to `EMAIL_USER` |
| `TAVILY_API_KEY` | No | the key from step 3 |

Or in a terminal, which asks for each value: `gh secret set EMAIL_HOST`, and so on.

### 5. Enable Actions and check delivery

1. Open the **Actions** tab. If GitHub asks, enable workflows.
2. Choose **Monitor official concerts → Run workflow**, pick **test-email**, and run it.
3. A message starting with `[TEST]` should arrive within a minute. Check spam too.

### 6. Do the first real run

Run the workflow again with **run**. Open the run to read its summary. Zero new events is the normal result when no tour is
announced. The workflow then commits `data/seen_events.json`, which shows that saving works.

### 7. Daily monitoring

Nothing to do. Once the workflow is on the default branch it runs **every day at 12:00 PM Pacific time**
(`America/Los_Angeles`), and follows daylight saving by itself.

## Good to know about timing

- This is a daily check, not a live feed. A new announcement can take **up to about a day** to reach you.
- GitHub may start scheduled runs late, or occasionally drop one, at busy times such as the top of the hour. Nothing is
  lost: each run looks back 30 days.
- In a *public* repository GitHub switches schedules off after 60 days without activity. The daily database commit counts as
  activity, and private repositories are not affected.

## Everyday use

**Read the logs:** Actions → a run → Summary. It lists failed sources, official posts about concerts, and unconfirmed finds.

**Workflow modes:** `run` is normal. `dry-run` checks everything but sends nothing and saves nothing. `test-email` sends an
invented sample.

**Change the time:** edit `cron` and `timezone` in `.github/workflows/monitor.yml`.

**Trust a new official site:** when HoYoverse links to a new concert site, its shows are picked up automatically through that
link. To keep watching the site in future years, copy a `[[partners]]` block in `config/sources.toml`. `evidence_url` must be
the HoYoverse page that links to it; the check refuses anything else. Then run `check-config`, as shown below.

**Add a city:** concerts in unlisted cities can be missed when a page has no structured data. Add a row to
`config/cities.toml`.

### Run it on your computer

```bash
python3 -m venv .venv && . .venv/bin/activate      # Python 3.12 or newer
pip install --require-hashes -r requirements-dev.txt
cp .env.example .env                               # fill in; never commit it
export PYTHONPATH=src

python -m genshin_watcher check-config
python -m genshin_watcher run --dry-run            # email preview goes to out/
python -m genshin_watcher test-email
pytest
```

## When an email is sent

| Situation | Email |
|---|---|
| New official announcement, city or date | Yes, once |
| Ticket status, prices, sale dates, ticket link, venue, time or cancellation changed | One update showing old and new values |
| Same event seen again, or reported by another source | No |
| A source is down, or a detail disappears from a page | No |
| Teasers, setlists, merchandise for a known concert | No |
| Not proven official | No; listed in the run summary |

If delivery fails, the event stays pending and the next run tries again.

## Troubleshooting

| What you see | What to do |
|---|---|
| `Missing email settings: ...` | Add the named secrets (step 4) |
| `The mail server rejected the login (code 535)` | Use an App Password; check `EMAIL_USER` |
| `The mail server does not offer TLS on this port` | Set `EMAIL_PORT` to 587 or 465 |
| Run is green but no email | Normal if the summary says 0 new events. Check delivery with `test-email` |
| `... has failed 3 runs in a row` | That source moved or changed format. Open its URL and update or remove it in `config/sources.toml` |
| `Licence notice missing or site moved` | The concert site changed. Look at it before editing `requires` |
| `Web search ... HTTP 401` / `HTTP 432` | Wrong key / monthly credits used up. Official feeds still work |
| `The event database could not be saved` | Check Settings → Actions → General → Workflow permissions, and branch protection rules |
| `The event database is unreadable` | Restore an older version: `git log -- data/seen_events.json`, then `git checkout <commit> -- data/` |

## Known limits

- **Social media is not read directly.** X, Facebook, Instagram and Weibo require paid or approved access, and YouTube's and
  Google News' feeds are closed to crawlers by their robots.txt. Something posted *only* there is found only if web search
  surfaces an official page about it.
- **Text inside images is not read.** If an announcement is only a poster, you still get an alert with the link, but without
  dates.
- **Some sites cannot be read.** Pages that need JavaScript or block automated visitors yield nothing. 54 Entertainment,
  HoYoverse's 2024 partner for several Asian cities, is one of them.
- **Ticket details depend on the seller.** Sold-out status and prices come from official pages and, where readable, the linked
  ticket shop. Eventim and Ticketmaster refused automated visits in testing, so a sell-out there may go unnoticed. Anything missing is shown as "Not announced" or "Could not be verified", never guessed.
- **A duplicate is possible in one rare case:** the email is sent, and then GitHub fails to save the database five times.

## How it is built

```text
.github/workflows/   monitor.yml (daily run), tests.yml (CI)
config/              sources.toml (who is trusted), cities.toml (places and timezones)
data/                seen_events.json (event database) and its backup copy
src/genshin_watcher/
  cli.py             commands and run summary
  pipeline.py        one run from start to finish
  sources/           official feeds, web search
  http.py            retries, rate limits, robots.txt, URL safety
  documents.py       pages to text, including HoYoverse event pages
  relevance.py       is this text about a Genshin concert?
  verification.py    is this source official?
  extraction.py      dates, places, prices, ticket status
  tracker.py         what is new, what changed
  storage.py         atomic JSON database
  notify.py          email
tests/               offline tests on saved copies of real pages
```

The only runtime libraries are `requests` and `beautifulsoup4`. Dependencies are pinned with hashes and GitHub Actions are
pinned to commit IDs. Page content is treated as untrusted: scripts are never run, every redirect is checked, and links to
private network addresses are refused.
