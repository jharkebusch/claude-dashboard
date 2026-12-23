# claude-dashboard

A local, live dashboard for Claude Code token usage: total tokens, the current
5-hour and weekly plan windows, the running session, and a per-model / per-project
/ per-session breakdown. Python standard library and one HTML file — no
dependencies, no build step, nothing leaves the machine except the call that reads
your own plan limits. Several machines can feed one dashboard — see below.

> **Unsupported by design.** Everything here reads Claude Code's own local files
> and one endpoint the CLI uses for `/usage`, none of which is a published API.
> It can change or stop working without notice. Nothing is written to Claude
> Code's state — the transcripts are only ever read.

```bash
python3 serve.py       # http://127.0.0.1:7581
```

The page updates itself: the server watches the transcript files and pushes an
event when new requests land, so a session in another terminal shows up within
seconds. Those pushes are coalesced (`notify_seconds`) and applied without
dimming the page, because an active session appends constantly and a redraw per
append looks like the page reloading itself. Only a deliberate action — changing
the range or project, or pressing **Refresh** — dims while it loads.

The **Refresh** button next to *Plan limits* asks the account endpoint again
straight away, on top of the 5-minute schedule. It is debounced (15 s) and a
failed press never stretches the automatic backoff; a successful one resets it.

The page is in three parts, split by what the filters change:

- **Now**: plan limits, running sessions and long sessions. Live, and the filters
  do not apply, except that ended long sessions follow them.
- **The range** (headed "Last 30 days" and so on): the range, project and machine
  filters sit in its heading, and everything in it follows them.
- **History**: all-time totals and the monthly workload, over every project and
  every range.

Running sessions and long sessions show three each; the rest wait behind
**Show N more**, which stays open across live updates.

## Docker

```bash
docker compose up -d             # http://127.0.0.1:7581
docker compose logs -f           # follow
docker compose down              # stop
```

The container mounts `~/.claude` **read-only** and keeps its database in a named
volume (`dashboard-data`), so it never writes to Claude Code's state. It runs as
uid 1000 — that is what makes the 0600 credentials file readable. If your user is
not uid 1000, pass your own:

```bash
DASHBOARD_UID=$(id -u) DASHBOARD_GID=$(id -g) docker compose up -d
```

The published port is bound to `127.0.0.1`, same as the host run.

Every day and hour boundary on the page is computed in the **container's**
timezone, and the base image is UTC — which would draw the by-hour chart shifted
from your wall clock and start "today" at the wrong moment. `compose.yaml` sets
`TZ` to `Europe/Berlin` for that reason; export `TZ` to override it.

Both ways of running it use the same `config.json`; the container overrides only
the paths and bind address through `CLAUDE_DIR`, `DATA_DIR`, `DASHBOARD_HOST` and
`DASHBOARD_PORT`. Only one of them can hold port 7581 at a time.

Add `restart: unless-stopped` to `compose.yaml` if you want it to come back with
the Docker daemon; by default it stays on-demand.

## Several machines

One dashboard can hold every machine you use Claude Code on. Each machine syncs
its own `~/.claude` into a directory named after it, and the server reads all of
them:

```
/srv/data/claude-dashboard/hosts/
    fedora/
        projects/
        stats-cache.json
    laptop/
        projects/
        stats-cache.json
```

Point `CLAUDE_DIR` at that root instead of a single `~/.claude` and nothing else
changes: the directory names become the machine names, and a machine that appears
later is picked up on the next pass. A directory with `projects/` directly inside
it is still read as one machine's own state, so the single-machine setup keeps
working exactly as it did.

Nothing has to be reconciled. Rows are keyed on the request id Claude Code
records per API call, which is unique across machines, so the same transcript
arriving twice costs a read and nothing else.

### Pushing from each machine

`sync/claude-dashboard-sync` is rsync with the right filters, and a systemd timer
to run it. `sync/claude-dashboard-agents` is a small service next to it that
uploads the list of open sessions as soon as one of them changes:

```bash
install -m 755 sync/claude-dashboard-{sync,agents} ~/.local/bin/
install -m 644 sync/*.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now claude-dashboard-sync.timer claude-dashboard-agents.service
loginctl enable-linger "$USER"      # so it also runs when you are not logged in
```

Settings go in `~/.config/claude-dashboard-sync.env`:

| Variable | Default | Meaning |
|---|---|---|
| `DASHBOARD_TARGET` | `contabo` | ssh destination of the machine running the dashboard |
| `DASHBOARD_REMOTE_ROOT` | `/srv/data/claude-dashboard/hosts` | the directory of machines on it |
| `DASHBOARD_MACHINE` | `hostname -s` | this machine's name, and its directory |
| `DASHBOARD_SYNC_CREDENTIALS` | `0` | also copy `.credentials.json` — see below |
| `DASHBOARD_URL`, `DASHBOARD_HOOK_TOKEN` | none | only for [answering permissions](#answering-permissions-on-it) |
| `DASHBOARD_CLAUDE_BIN` | `~/.local/bin/claude` | the Claude Code binary that list comes from. An absolute path, because a systemd user unit has no `~/.local/bin` on its `PATH`. |

It never passes `--delete`. Claude Code prunes transcripts after about a month
and the dashboard's database is the only place those months survive, so deleting
the server's copy in step with the local one would throw that history away on
every run. Transcripts are append-only, so after the first run each pass moves
very little.

The timer's interval is the freshness of everything the page reads from the
transcripts — the running-session dots go stale by up to that long. A minute is
a reasonable default.

The session list is `claude agents --json`, uploaded as `agents.json` for the
live status in the **Long sessions** table and for [a device](#a-small-display).
The service watches the state files Claude Code writes for each session and runs
the command only when one changed, and every 30 seconds besides. It adds to each
running session when its status changed (`since`), whether it was never used
(`unused`) and whether its last turn ended in an API error (`error`), because the
command says none of that. The list is written whole and renamed into place,
which also stamps it with the server's clock: the server stops trusting a
machine's list once it is three minutes old, and that machine's sessions then
read as "unknown" rather than as whatever they last were. The script checks that
`claude agents` is a subcommand before calling it — a Claude Code without it
would read "agents" as a prompt and start a session.

### A small display

`GET /api/sessions` is for a device that only shows which session needs you, such
as an old phone on the desk. It exists once `DASHBOARD_DEVICE_TOKEN` is set on the
server (`openssl rand -hex 32`), and wants it as `Authorization: Bearer <token>`.
A new token locks the old device out.

The answer is an event stream. Every change sends the whole list, and a comment
every five seconds says the line is still up:

```
data: {"sessions": [{"id": "…", "machine": "laptop", "project": "api", "title": "Fix the login", "status": "working", "since": 1798048255289, "over_mark": null}], "requests": [], "silent": [], "limits": [{"window": "week", "percent": 71, "resets": 1798185892545}]}
```

| `status` | Meaning | Listed for |
|---|---|---|
| `approval` | waits for you to allow something, see `requests` | as long as it lasts |
| `terminal` | has a dialog open that can only be answered there | an approval as long as it lasts, a question 12 hours |
| `error` | the last turn ended in an API error | 12 hours |
| `input` | asked you something | 12 hours |
| `working` | a turn is running | as long as it lasts |
| `done` | the turn is over | 15 minutes |

They come in that order, the longest wait first. `since` is when the status
changed, in milliseconds. `silent` names the machines whose list is older than 90
seconds; their sessions are left out rather than shown as current. Only a
background session says that its turn ended with a question, any other one reads as
`done`. `over_mark` is the size of a session in tokens once it is past the handoff
mark, else `null`. `limits` holds the plan's `week` and its five-hour `session`; a
number older than 30 minutes, or from a window that is over, is left out.

`GET /api/sessions/<id>` says more about one session of that list, any other id is a
404:

```
{"message": {"text": "All tests pass.", "at": 1798048255289}, "branch": "main", "prs": ["api#12"], "context": 189209, "mark": 300000}
```

`message` is the last thing Claude said, or `null`. It comes from the transcripts and
is as old as their last upload. Whoever holds the token can read it, so think about
where the display stands.

The page itself has no login, so a device that should see nothing else needs a
way in that only leads to `/api/sessions`, what is below it, and `/api/answer`, such
as a reverse proxy on a port of its own.

### Answering permissions on it

The device can answer Claude Code's permission requests, questions and plans.
Whoever holds its token can then allow commands on your machines, so keep both
tokens to yourself and the server off the internet.

`sync/claude-dashboard-approve` is a `PermissionRequest` hook. Set
`DASHBOARD_HOOK_TOKEN` on the server, a second `openssl rand -hex 32`, and on each
machine add to `~/.config/claude-dashboard-sync.env`, which nobody else should be
able to read (`chmod 600`):

```
DASHBOARD_URL=https://dashboard.example.ts.net
DASHBOARD_HOOK_TOKEN=…
```

The address has to be `https`, except for `http://127.0.0.1`. Then
`install -m 755 sync/claude-dashboard-approve ~/.claude/`, so that machines which
share that directory share the hook too, and add it to `~/.claude/settings.json`:

```json
{
    "hooks": {
        "PermissionRequest": [
            { "hooks": [{ "type": "command", "command": "~/.claude/claude-dashboard-approve", "timeout": 43200 }] }
        ]
    }
}
```

A request shows up in the stream as `{"id", "session", "machine", "project",
"title", "tool", "text", "note", "questions", "since"}`: `text` is the whole
command or plan, or every field of another tool, and `note` the folder and whatever
else a command or plan came with. An `Edit` ends with its change as a diff, every
line of it after `- `, `+ ` or two spaces. Characters that show as nothing, look like a
space or reorder the text are spelled out, such as `\u{202e}`. One longer than
32 KB is left to the terminal. The device answers with `POST /api/answer` and
`{"id": "…", "answer": "allow"}` or `"deny"`; the first answer counts, a later one
gets a 409.

`questions` is empty except for `AskUserQuestion`. There it lists `{"question",
"multiple", "options": [{"label", "description"}]}`, and to allow it the device adds
`"choices": [[1], [0, 2]]`, for each question the indexes of the chosen options.
Allowing a plan (`ExitPlanMode`) switches the session to auto mode, declining it
makes Claude ask what to change.

It never allows anything by itself. Without a connection within a second, without
an answer, or after any error the hook says nothing and Claude Code's own dialog
decides. That dialog stays usable all the time, and answering there takes the
request off the device. Two cases have no dialog while the hook runs, a subagent
and `claude -p`; there it waits about 3 minutes, and without a device a second at
most.

Requests are kept in memory only and never logged. One that its machine stopped
asking about, because the session ended or the machine went to sleep, is dropped
after 10 seconds.

### Plan limits across machines

The percentages come from one account endpoint, so one token answers for every
machine, but the token has to reach the server. Set `DASHBOARD_SYNC_CREDENTIALS=1`
on at least one machine and its `.credentials.json` is synced with the
transcripts. That is a real widening — an OAuth token for your Claude account
then lives on the dashboard host — and it is worth doing only if you trust that
host as much as the machine that owns the token. Without it everything else still
works: the limits panel falls back to the same two windows measured from the
transcripts.

Whichever synced credentials file was written most recently is the one read.
Claude Code rotates the token in place, so the machine you used last carries the
copy least likely to have expired; `limits_host` pins a specific machine instead.

### What the merge is exact about, and what it is not

Tokens, requests, sessions, projects and every chart drawn from transcripts are
exact — each request is counted once, on the machine that made it.

The all-time and by-month figures lean on each machine's `stats-cache.json`, and
those stop on different days. Each machine's cache is topped up with that
machine's own transcripts from that machine's own `lastComputedDate`, so nothing
is counted twice — but a month drawn past the *earliest* of those dates is
missing whatever the machine that stopped first would have added. The by-month
note carries that earliest date for exactly this reason.

### Filtering

Once more than one machine is present, a **Machine** dropdown appears beside the
project filter and scopes the page the same way, a **Machine** tab on the **Breakdown** card breaks the
selected range down, and each session carries the machine it ran on. With a
single machine none of that is drawn.

### Upgrading an existing database

A database written before this existed has no machine on its rows. It is migrated
in place on the next start: the column is added and every existing row is stamped
with `DASHBOARD_LOCAL_HOST`, rather than the database being rebuilt — Claude Code
has long since pruned the transcripts behind the older rows, and that database is
the only copy of them. Set that variable to the name the machine will sync under
**before** the first start, or its history reads as a machine of its own.

A database written before the **Long sessions** card has read every transcript
for its requests only. On the first start after the upgrade it reads every
transcript once more, from the beginning, to pick up the session records; each
write is an insert-or-ignore or an upsert, so no request is counted twice. The
page waits while that runs — a few seconds per gigabyte of transcripts.

## Where the numbers come from

| Figure | Source |
|---|---|
| Tokens, requests, sessions, projects | `~/.claude/projects/**/*.jsonl` — every assistant turn records its exact `usage` |
| All-time totals | `~/.claude/stats-cache.json` (`modelUsage`) plus every transcript dated after its `lastComputedDate` |
| Plan percentages and reset times | `GET /api/oauth/usage` on your Claude account — the same endpoint `/usage` uses |
| API-equivalent cost | `pricing.json` × the token split, computed locally |
| Workload by month | `~/.claude/stats-cache.json` (`dailyActivity`) — sessions, messages and tool calls per day |

**Running sessions** lists every Claude Code window you have open — several
commonly run at once, one per project — with a live dot for anything that wrote
in the last 5 minutes and an idle marker up to 15. Sessions Claude Code starts
programmatically are excluded from that list and counted alongside it instead:
plugin hooks such as the security reviewer open a fresh session per run, and a
handful of those would otherwise crowd out the windows you actually opened. They
are still real spend, so they stay in every total and appear in the sessions
table marked `auto`. The signal is the `entrypoint` each transcript records —
`cli` for a session you type in, `sdk-py` for one a plugin started.

Each of those rows also shows the context the session carries now, the same
figure the **Long sessions** table reads (below). With `handoff_tokens` set, both
lists measure it against that mark instead of the context window — the point at
which you hand a session off to a fresh one — so a window that needs a handoff
soon shows it on the page rather than only in the session itself. The sum is the
last main-thread request's input plus cache reads and writes, which is what a
hook watching the transcript would measure.

**Long sessions** is for the sessions that are hard to find again: background
sessions (`claude --bg`, which records `sessionKind: "bg"`), sessions started
from a handoff, and any session that has been compacted. A session its machine
reports open is always listed; ended ones follow the filters. Each row reads,
from the transcript:

- the context it is carrying now — the prompt size of its last main-thread
  request, or what it was compacted to when a compaction is newer — against
  `handoff_tokens`, or `context_window` when no handoff mark is set
- its compactions, from the `compact_boundary` records (size before and after,
  manual or automatic)
- Claude Code's own latest away summary, the PRs it opened, its Remote Control
  link and the handoff file it was started from

and, from that machine's `agents.json`, whether it is still open and in what
state, in the CLI's own words: `working`, `done` or `blocked` for a background
session, `busy` or `idle` for any other. That decides how to
get back in: `claude attach <id>` while it runs in the background,
`cd <dir> && claude --resume <id>` once it has ended. The row itself shows the
context and the number of compactions; the arrow at its start opens the rest,
the command to get back in included. A name the session was
given (`--name`, `/rename`) is shown over the generated title everywhere on the
page, since that is what `/resume` and `claude attach` show. Subagent records
carry their parent's session id and are ignored for all of this.

The **Branch** tab of the **Breakdown** card is the closest the transcripts come to what a piece of work cost.
Cost per pull request is not there to be had: Claude Code records a link only for
GitHub PRs, and a session that opens one often opens several, so a session's cost
has no single PR to land on. Every request does record the git branch it ran on,
whatever the host. Rows are keyed on the branch name alone, because a session in a
worktree is labelled by its folder (`server`, `web`), so one branch would
otherwise split across several project names; the price is that two repositories
with a same-named branch share a row. `main`, `master` and a detached `HEAD` are
not one piece of work, so they are totalled in the tab's note instead of listed.
Some work done inside a worktree is recorded under `main` all the same, and that
part never reaches its branch. The tab follows the range, project and machine filters, so
a branch older than the range shows only the spend inside it.

**By hour** puts today's bars against the day you usually have, on one shared
scale. The baseline is a mean over *active* days — days you used Claude at all —
so a week away does not quietly flatten it toward zero, and it is a mean over the
whole day count rather than per hour, which is what lets the hours you are
normally asleep read as quiet instead of being averaged away. It follows the
range, project and machine filters like everything else.

Two days are deliberately left out of it. **Today**, because at 10:00 it
contributes nothing to the evening hours and would drag the baseline below the
day it is being compared against. And **partial days at the far end**: the `24h`
and `7d` ranges are rolling timestamps, so bounding the baseline by one would cut
the oldest day off mid-morning and understate those hours — every day counted is
a whole one. Under two complete days there is no habit to speak of, so the line
is dropped and the note says so; at `24h` that is always the case.

**Tokens per day** carries the same usual-day level as a flat line, on the same
rule — active days, today excluded — so each bar reads as above or below normal
at a glance.

**Workload by month** is the one card that is not about tokens, and it is
measured in sessions and messages for a reason. The transcripts reach back about
a month; only the stats cache goes back to your first session. Its per-day token
figures (`dailyModelTokens`) count input and output alone, so a month there is
tens of millions against the billions the rest of the page reports — the same
unit trap described below. Its *activity* counts have no such problem, so that is
what the months are drawn in.

Those counts are never mixed with the transcripts either. Measured against
transcript request counts on the same days, `messageCount` runs anywhere from
0.5× to 14× — the two count different events. So the card stops where the cache
stops: `lastComputedDate`, which trails the present by days, which is why the
current month is usually absent and the note carries the cutoff. Months cut short
at either end — the first, which starts at your first session, and the last,
where the cache stopped — are drawn faint and marked `partial`, so a short bar is
never read as a quiet month. The card ignores the range and project filters: the
stats cache has no project dimension, and a 30-day range would empty it.

Three details worth knowing:

- **One API response is written as several assistant records**, one per content
  block, each carrying an identical copy of `usage`. Rows are keyed on the request
  id for that reason — summing the records naively roughly triples every figure.
- **Transcripts are pruned after about a month.** That is why all-time figures lean
  on the stats cache; the daily chart, sessions and projects only cover the window
  the transcripts still hold (shown in the footer).
- **`dailyModelTokens` in the stats cache counts only input + output**, not cache
  reads and writes, so it is deliberately unused — mixing it with transcript
  totals would compare different things.

## Cost

Your Max subscription bills none of this. The cost column is what the same traffic
would list at on the Claude API, computed from `pricing.json` (USD per million
tokens, with the documented cache multipliers: reads ×0.1, 5-minute writes ×1.25,
1-hour writes ×2). Edit that file when prices change, or set `show_cost` to `false`
in `config.json` to drop cost from the page entirely.

## Credentials

`limits.py` reads the OAuth access token from `.credentials.json` on each
poll and sends it only to `api.anthropic.com`. It is never cached, logged, or
written anywhere. Claude Code rotates that token itself — the file is re-read every
time rather than held — and if it ever goes stale the page says so and keeps
showing the locally measured token counts, which do not depend on it.

That endpoint rate-limits on a quota window it does not disclose — a 429 comes
back with `Retry-After: 0`, which is no guidance at all — and the quota is shared
with anything else on the account that reads it, Claude Code's own `/usage`
included. So it is polled slowly (see `limits_refresh_seconds`)
and independently of the transcript watcher, which is local file I/O and stays on
its few-second loop. A failed call doubles the interval up to an hour, honouring
`Retry-After` when the endpoint sends one, and resets to the configured interval on
the next success. Meanwhile the last good percentages stay on screen labelled with
their age rather than disappearing, since reset times do not move between polls —
and that last good read is stored in the database, so a restart during a
rate-limited window still shows them instead of an empty panel. The stored read
also carries its own timestamp into the schedule, so restarting the server
repeatedly — rebuilding the image, say — does not spend a call each time.

If the percentages are unavailable anyway, the panel falls back to the same two
windows measured from your transcripts, which never depended on the endpoint, and
the note says when the next attempt is due. Backoff tops out at 15 minutes, so
recovery is picked up on its own; **Refresh** forces the question immediately.

## Configuration (`config.json`)

| Key | Meaning |
|---|---|
| `host`, `port` | Bind address. `127.0.0.1` keeps it off the network. |
| `claude_dir` | Where Claude Code keeps its state, or a directory of one such directory per machine. `~` is expanded, and `CLAUDE_DIR` overrides it. |
| `local_host` | Name for the rows read from a single `~/.claude`; empty means the system hostname. `DASHBOARD_LOCAL_HOST` overrides it. Unused when a directory of machines is mounted. |
| `limits_host` | Machine whose credentials file the plan-limits call reads; empty means the most recently written one. `DASHBOARD_LIMITS_HOST` overrides it. |
| `poll_seconds` | How often transcripts are checked (a full pass over ~650 files is a few ms) |
| `notify_seconds` | Shortest gap between pushes to the page. An active session appends every few seconds; redrawing on each one reads as the page reloading itself, so updates are coalesced. |
| `limits_refresh_seconds` | How often the account endpoint is called. Default 300, floored at 120 — it rate-limits, and the reset times it returns only move once every few hours. |
| `show_cost` | Show or hide every cost figure |
| `default_range` | Range selected on load |
| `context_window` | Tokens the session tables measure a session's current context against when `handoff_tokens` is not set (default 1,000,000) |
| `handoff_tokens` | Context size at which you hand a session off. When set, **Running sessions** and **Long sessions** measure context against it; `0` or absent keeps `context_window` |
| `series_colors` | Optional model → colour pins that win over the automatic colours (below) |

### Model colours

Colours are assigned automatically, so a model that ships next month gets one
instead of the grey "Other". The eight most recently used models each hold one of
eight colours (`PALETTE` in `serve.py`): a model takes a free colour when it first
appears and keeps it until eight other models have been used more recently, and
then the newcomer takes its colour. Everything else is "Other", and still appears
by name in the by-model table and the daily chart's tooltip.

The palette's order keeps each pair of neighbours apart on the dark surface under
every colour-blindness check. Pairs further apart are not all safe: orange and red
are hard to tell apart even with normal vision, and amber and orange with
red-green colour blindness. In a stacked bar any two models can touch, so such a
pair can end up side by side; the legend, the tooltip and the data table name
every model. Only four colours pass against every pair, which left most of a long
range grey, so eight was chosen over four. If you change the palette, re-validate
rather than picking by eye.

The assignment is worked out over all requests, never the filtered ones, so a
filter never repaints a model. It is kept in the database (`meta`, key
`model_colors`) rather than derived from first use, because a machine that syncs
late adds older rows that would reorder a derived one. Rebuilding the database
assigns the colours afresh.

`series_colors` pins a model to a colour and wins over the automatic slot. A
pinned colour leaves the automatic palette, so pinning a model you no longer use
leaves fewer colours for the rest.

## Files

| File | Role |
|---|---|
| `ingest.py` | Transcript → SQLite. Tracks a byte offset per file, so each pass reads only what was appended, and keys rows on the request id (usage is repeated once per content block). |
| `limits.py` | Reads the account usage endpoint |
| `serve.py` | Aggregation queries, JSON API, SSE, static page |
| `index.html` | The whole front end |
| `sync/` | What pushes one machine's state to the dashboard: rsync on a systemd timer, and a service for the open sessions |
| `tests/` | Standard-library `unittest`, no dependencies |
| `data/usage.db` | Derived cache. Safe to delete — a rebuild takes about a second. |

Run `python3 ingest.py` on its own to rebuild the database without starting the
server.

## Tests

```bash
python3 -m unittest discover
```

Nothing is mocked: the tests build a real SQLite database in memory and hand it
to the same query functions the server uses. They point `DATA_DIR` and
`CLAUDE_DIR` at a temporary directory before importing `serve`, which opens its
database at import time — your real `~/.claude` is never touched.
