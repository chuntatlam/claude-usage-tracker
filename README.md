# Claude usage tracker

See how much of your Claude subscription you're using, across the Claude apps (web, desktop, mobile)
and Claude Code combined, and whether you're under-using your plan.

![Now tab showing 5-hour and weekly limits, with sample data](docs/now.png)

- **Combined limits:** 5-hour and weekly usage, reset times and pace.
- **History:** the last week, month, half year or year, with a plain verdict.
- **App and Claude Code split:** an automatic estimate of how much each one used.
- **Money:** what your usage would cost through the API, and how much of your subscription goes unused.
- **Claude Code detail:** usage by day, project, model and time of day.
- **Light and dark themes:** follows your system, or choose one yourself.
- **CSV export:** weekly and daily history.
- **No background process:** it records in a fraction of a second when Claude Code updates its status line.
- **Private:** your usage data stays on your computer. The tracker never reads your Claude login.

This is an unofficial project, not made or endorsed by Anthropic.

## The dashboard

**Now** shows your current limits, pace and daily detail. The other two tabs look back.

**History** compares each week with your limit, and shows monthly totals and the times you use Claude Code.

![History tab showing used and unused weekly allowance, with sample data](docs/history.png)

**Money** shows what your usage would cost through the API and what goes unused.

![Money tab showing API-equivalent cost and unused subscription, with sample data](docs/money.png)

It needs a recent browser, roughly Safari 17.5, Chrome 123 or later.

## How is this different from `/usage`?

Claude Code's built-in `/usage` is the better choice for checking your limits right now: it fetches them
when you open it, and it shows what is using them up. This tracker adds what needs a record over
time: past weeks compared with your limit, whether you're under-using your plan, what your usage would
cost through the API, and what the unused part of your subscription is worth.

## Requirements

- A Claude subscription that reports plan limits to Claude Code (such as Pro or Max)
- Claude Code in the terminal
- [uv](https://docs.astral.sh/uv/getting-started/installation/), which sets up Python 3.9 or later for you

Built and used on macOS.

## Install

Clone or download this repository to a folder you'll keep, and open a terminal in that folder.

**1. Set up the environment**

    uv venv --python ">=3.9"             # creates .venv
    source .venv/bin/activate
    uv pip install -r requirements.txt   # nothing to install yet; uv may warn that the file is empty

**2. Start tracking**

    python tracker.py install   # adds a status line to ~/.claude/settings.json (with a backup)
    python tracker.py serve     # opens the dashboard at http://127.0.0.1:8787

**3. Add your price**

Enter what you pay per month in the Money tab. Everything else is automatic.

In a new terminal, run `source .venv/bin/activate` again before using the commands below.

The status line uses the Python that ran `install`, so keep the `.venv` folder. If you delete it,
recording stops until you recreate it or run `install` again.

There are no third-party packages, so uv is optional: with Python 3.9 or later you can skip step 1 and
use `python3` in place of `python`.

Recording happens whenever you use Claude Code; the dashboard only needs to run while you look at it.
`install` won't replace a status line you already have. If you move the folder, run `uninstall` first
and `install` again afterwards.

## Commands

    python tracker.py show                          # summary in the terminal
    python tracker.py history --weeks 26            # week-by-week trend and verdict
    python tracker.py plan --price AMOUNT           # what you pay per month, in US dollars
    python tracker.py export weekly > usage.csv     # or: export daily
    python tracker.py log --five 42 --week 61       # enter figures from Claude > Settings > Usage
    python tracker.py uninstall                     # remove the status line, keep the history
    python test_tracker.py                          # run the tests

`log` is optional: app usage is included in the next reading from Claude Code.

## Where the numbers come from

| Number | Source | Covers |
|---|---|---|
| 5-hour and weekly % | Plan limits Claude Code passes to its [status line](https://code.claude.com/docs/en/statusline), or your manual entries | [All Claude apps and Claude Code](https://support.claude.com/en/articles/11145838-using-claude-code-with-your-pro-or-max-plan) |
| Projects, models, tokens | Transcripts in `~/.claude/projects` | Claude Code on this computer |
| App vs Claude Code split | Estimate, see below | 5-hour and weekly windows |

## Am I under-using my plan?

The history shows the share of each weekly allowance you used. The verdict averages the last four
completed weeks that have readings, and needs at least two: below 50% is under-using, 50-85% is good
use, above 85% is most of it. These cut-offs are this project's own, in `utilisation()` in `tracker.py`.
Weeks without a reading show "?" and don't count. "At least" means no reading in the week's final day.

## How the money figures work

- **Claude Code at API prices** uses real token counts and list prices.
- **Claude app at API prices** is an estimate, because app token counts aren't available. During steady
  Claude Code work the token cost is known, so the tracker learns what 1% of the weekly limit is worth,
  then values the rest of your usage at that rate. Stretches with a pause over 20 minutes are ignored,
  as you may have been using the app. This is automatic and improves with use. Dollar estimates
  appear once it has seen the weekly figure rise by three points this way.
- **Subscription unused** is your fee multiplied by the share of the weekly allowance you didn't use.
- **Extra work available** is the unused allowance at the same estimated API rate. It's only a loss if you
  had work for Claude to do.

Averages cover the last four completed weeks with readings. Until one completes, figures use this week's pace.

## Limits

- **Allowance history starts when you install.** Past percentages aren't available to import. Claude Code
  value goes back as far as your saved transcripts.
- **The first week's daily figures are incomplete.** Usage from before the first reading counts towards the
  weekly total, but can't be tied to a day.
- **Readings update when Claude Code gets a reply.** App-only usage shows up at your next Claude Code
  reply, or when you enter it by hand, and is dated then.
- **There is no per-chat detail for the Claude apps.** They count towards the percentages only.
- **App figures are estimates.** They assume app use counts towards the limits as API prices would suggest,
  and are least reliable at first. Using both at once makes the app look smaller. "Claude app" also
  includes Claude Code on other computers.
- **Dollar values are API-equivalent**, for comparing work. They are not what you pay. Prices are in
  `PRICES` in `tracker.py`.

Token details are saved about once an hour while you use Claude Code, so they outlast its transcripts,
which it deletes after 30 days by default. History is stored in `~/.claude-usage-tracker/usage.db`. Delete that folder to erase it.

## Licence

[MIT](LICENSE)
