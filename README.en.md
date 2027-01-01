# Genshin Orchestra Watcher

[Português](README.md) · **English**

A monitor that looks once a day for **official** Genshin Impact orchestral concerts anywhere in the world and sends an email when one is announced or changes. It runs entirely on GitHub Actions, with no server. Emails and logs are in English.

**[Visit the website](https://maria-brito15.github.io/genshin-orchestra-watcher/)** (in Portuguese)

![Python 3.12+](https://img.shields.io/badge/Python-3.12+-3776AB?logo=python&logoColor=white)
![GitHub Actions](https://img.shields.io/badge/GitHub_Actions-2088FF?logo=githubactions&logoColor=white)
![tests pytest](https://img.shields.io/badge/tests-pytest-0A9EDC?logo=pytest&logoColor=white)

> Independent personal project, not affiliated with HoYoverse.

## Contents

- [Features](#features)
- [Tech stack](#tech-stack)
- [How it works](#how-it-works)
- [Setting up on GitHub](#setting-up-on-github)
- [Running locally](#running-locally)
- [Everyday use](#everyday-use)
- [Project structure](#project-structure)
- [Implementation decisions](#implementation-decisions)
- [Security](#security)
- [Tests](#tests)
- [Limits](#limits)
- [Troubleshooting](#troubleshooting)

## Features

- Reads the official news channels in nine languages, plus HoYoLAB
- Reads HoYoverse's event pages and three official concert sites
- Optional web search, also in nine languages
- Email with city, venue, dates, times, tickets, prices and the evidence that the event is official
- One alert per event, and another only when something important changes
- Summary of each run on GitHub, with failed sources and unconfirmed finds

## Tech stack

| Layer | Choice |
|---|---|
| Language | Python 3.12+ |
| Requests and HTML | `requests` and `beautifulsoup4` |
| Web search | Tavily API, optional |
| Email | SMTP with TLS, in HTML and plain text |
| Storage | JSON file in the repository itself |
| Tests | pytest and Ruff |
| Scheduling | GitHub Actions |

## How it works

1. GitHub Actions starts the check every day at 12 PM Pacific time (`America/Los_Angeles`), adjusting to daylight saving by itself.
2. The system reads the official sources and follows the links in posts about concerts.
3. Each page is classified by its origin, and only official ones trigger an alert.
4. Dates, venues and tickets are extracted and compared with what was already known.
5. News is sent by email, and the event file is saved in the repository.

### What counts as official

Wording, logos and search results are never proof. What matters is **where** the information was published:

| Level | Origin | Triggers an alert |
|---|---|---|
| 1 | HoYoverse's own pages | Yes |
| 2 | Registered concert site that HoYoverse has linked to and that still shows its licence notice | Yes |
| 3 | Page linked directly from a level 1 or 2 concert page, such as a ticket shop | Yes |
| – | Everything else: listings, news and fan pages | No. It goes in the summary and, unless it says it is unofficial, in the unverified email |

### When an email is sent

| Situation | Email |
|---|---|
| New announcement, city or date | Yes, once |
| Change to tickets, prices, venue or time, or a cancellation | Yes, with the old and new values |
| Known event seen again or in another source | No |
| Source offline, or a detail that disappeared from the page | No |
| New find with no proof that it is official | Separate `[UNVERIFIED]` email, at most one a day |
| Event that calls itself fan-made or unofficial | No |

If delivery fails, the event stays pending and the next run tries again.

## Setting up on GitHub

You need a **private** repository with this code on the default branch and an email account with SMTP. To create the repository from a local copy:

```bash
gh repo create genshin-orchestra-watcher --private --source=. --push
```

1. **Email password.** On Gmail, turn on 2-Step Verification and create an [app password](https://myaccount.google.com/apppasswords). The normal password does not work.
2. **Search key, optional.** Create a [Tavily](https://app.tavily.com) account. The free plan has 1,000 credits a month, and the project uses about 460.
3. **Secrets.** In **Settings → Secrets and variables → Actions**, add the variables below.
4. **Email test.** In the **Actions** tab, enable workflows if GitHub asks. Open **Monitor official concerts → Run workflow** and choose `test-email`. A message with `[TEST]` in the subject should arrive. Check spam too.
5. **First check.** Run it again with `run` and read the summary. Zero new events is normal when no tour is announced.

After that, the daily check happens by itself.

### Environment variables

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `EMAIL_HOST` | yes | – | SMTP server. On Gmail, `smtp.gmail.com` |
| `EMAIL_USER` | yes | – | Sending account |
| `EMAIL_PASSWORD` | yes | – | App password |
| `EMAIL_TO` | yes | – | Who receives the alerts. Separate several addresses with commas |
| `EMAIL_PORT` | no | `587` | `587` or `465` |
| `EMAIL_FROM` | no | `EMAIL_USER` | Sender shown |
| `TAVILY_API_KEY` | no | – | Turns on web search |

## Running locally

```bash
git clone https://github.com/maria-brito15/genshin-orchestra-watcher.git
cd genshin-orchestra-watcher
```

```bash
python3 -m venv .venv
source .venv/bin/activate   # on Windows: .venv\Scripts\activate
pip install --require-hashes -r requirements-dev.txt
cp .env.example .env        # fill in the values
export PYTHONPATH=src       # on Windows: set PYTHONPATH=src
python -m genshin_watcher run --dry-run
```

**Never commit the `.env` file.**

| Command | What it does |
|---|---|
| `python -m genshin_watcher run` | Checks, sends the emails and saves |
| `python -m genshin_watcher run --dry-run` | Checks without sending or saving. If there is an alert, the preview goes to `out/` |
| `python -m genshin_watcher test-email` | Sends a test email with an invented event |
| `python -m genshin_watcher check-config` | Checks the configuration files |

## Everyday use

| Task | How to do it |
|---|---|
| See the result of a run | **Actions** → run → **Summary** |
| Change the time | Edit `cron` and `timezone` in `.github/workflows/monitor.yml` |
| Register an official site | Copy a `[[partners]]` block in `config/sources.toml`. `evidence_url` must be the HoYoverse page that links to the site |
| Read the dates of an organizer with no licence notice | Add a `[[linked_pages]]` block to `config/sources.toml`. It only counts if HoYoverse links directly to the page |
| Add a city | Add a row to `config/cities.toml` |
| Turn off the unverified email | Set `unverified_email = false` in `config/sources.toml` |
| Get HoYoFair alerts | Delete its entry under `[exclusions]` in `config/sources.toml` |

After changing the configuration, run `check-config`.

## Project structure

```
.github/workflows/
├── monitor.yml          # daily check and manual runs
└── tests.yml            # tests
config/
├── sources.toml         # trusted sources, exclusions and search
└── cities.toml          # cities and time zones
data/seen_events.json    # events already known
docs/                    # project website (GitHub Pages)
src/genshin_watcher/
├── cli.py               # commands and run summary
├── pipeline.py          # one run, from start to finish
├── sources/             # official channels and web search
├── browser.py           # isolated Chrome for pages that depend on JavaScript
├── http.py              # retries, limits, robots.txt and URL validation
├── documents.py         # turns pages into text
├── relevance.py         # recognises text about Genshin concerts
├── verification.py      # decides whether the source is official
├── extraction.py        # dates, venues, prices and tickets
├── tracker.py           # what is new and what changed
├── storage.py           # safe JSON writing
└── notify.py            # emails
tests/                   # tests with copies of real pages
```

## Implementation decisions

- **When in doubt, no alert.** A false alert is worse than a missed event. Anything without proof never enters the official alert, only the `[UNVERIFIED]` email, which can be turned off.
- **Nothing made up.** Missing information is shown as not announced or not verified.
- **JSON database in the repository.** It needs no server and keeps the history in Git.
- **30-day window.** Each run rereads recent posts, so a missed run does not miss announcements.
- **HoYoFair off by default.** HoYoverse presents it as a fan-work programme, and the focus here is official orchestral concerts.

## Security

- Credentials only in GitHub Secrets or the local `.env`, and never in logs
- Scripts run only on trusted pages that arrive empty, in an isolated Chrome with no network of its own and no access to the credentials
- Redirects are checked and private network addresses are blocked
- Dependencies pinned by hash and actions pinned by commit
- Workflows with minimal permissions

## Tests

```bash
ruff check .
pytest
```

The tests do not access the internet or send emails. On GitHub, they run on Python 3.12, 3.13 and 3.14.

## Limits

- **Daily check.** An announcement can take about a day to arrive. GitHub may also delay or skip a run.
- **Social media.** X, Facebook, Instagram, Weibo and YouTube are not read directly. The web search looks for posts from the official X and Facebook accounts, but may miss some.
- **Images.** Text in posters is not read. The alert arrives with the link but without the dates.
- **Blocked sites.** Eventim and Ticketmaster refused automated access in testing, so a sell-out may go unnoticed. Pages that depend on JavaScript are opened in Chrome, up to six per run, and can still fail.
- **Repeated email.** This can happen if delivery works and GitHub then fails to save the event file.
- **Public repository.** GitHub disables schedules after 60 days without activity. Private repositories are not affected.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `Missing email settings` | Secrets are missing. Add the ones named in the message. |
| `The mail server rejected the login (code 535)` | Use an app password and check `EMAIL_USER`. |
| `The mail server does not offer TLS on this port` | Use port `587` or `465` in `EMAIL_PORT`. |
| The run succeeded but no email arrived | Normal with zero new events. Check delivery with `test-email`. |
| `has failed 3 runs in a row` | The source changed address or format. Update or remove it in `config/sources.toml`. |
| `Shows on ...: none can be read` | The page opens but its shows are gone. Check whether the format changed or the tour was taken down. |
| `Licence notice missing or site moved` | The concert site changed. Look at the page before editing `requires`. |
| `HTTP 401` or `HTTP 432` in search | Wrong key, or the month's credits are used up. Official sources keep working. |
| `The event database could not be saved` | Check **Settings → Actions → General → Workflow permissions** and the branch protection rules. |
| `The event database is unreadable` | Restore an earlier version: `git checkout <commit> -- data/` |

---

Developed by [Duda P. Brito](https://dudabrito.netlify.app/)

If this tool helped you, [buy me a coffee on Ko-fi](https://ko-fi.com/dudapbrt) ☕
