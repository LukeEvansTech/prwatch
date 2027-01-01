# prwatch

A dashboard for the pull requests of one or more GitHub accounts, and for the
automated sweep that works them. The sweep (a scheduled agent that merges dependency bumps,
fixes what a small change can fix and hands the rest to a person) stays where it is; this app
shows what is open, what needs a person, what the sweep did to every pull request and what it
has learned.

It decides nothing and, unless set up to [open pull requests for pushed
branches](#pull-requests-for-pushed-branches), changes nothing outside its own database. The **Delegate** button
records that an item is the sweep's to finish; the sweep reads the list from `/delegations` at
the start of its next pass.

Put every path behind a sign-in except `GET /delegations`, which the sweep has to reach, and
serve that one on a private network only: it lists a repository, a number, a key and a time
for each delegated item, private repositories included, and what was shown when the button was
pressed. That way a delegation can only come from a signed-in page.

`revision` identifies the head commit, the numbered survey section or the title and Markdown
of a survey issue without sections. `entry_id` covers the title, reason, main link, action
labels, destinations, primary flags, command and optional plan fingerprint (`plan_id`) of
a **Needs you** entry. Button order does not matter. A report press with an entry ID
appears in the feed while its entry matches the same item, with a plan fingerprint when
present. When GitHub has identified the repository, the Delegate, Done and Put back buttons
also send its numeric `repo_id`. Echo it on phone requests so actions stay with the
original repository. Older clients can still delegate under names that have never
been reused. For a reused name, use the current web form or a phone that sends the ID.
Review and press again after an entry ID changes. If a press returns 409, reload the page first.

## Pages

- **Needs you**: what the sweep's last pass handed over, each with why, the page to act on and
  the command to paste. **Delegate to the loop** hands an item back to the sweep
  as your go-ahead for that one item; an open pull request's own page has the same button.
  The pull request or issue it hands over is written beside it.
- **Pull requests**: every open pull request, its checks, whose it is (the sweep's or
  hand-written) and the last thing the sweep did to it.
- **History**: everything the sweep did, by pull request, package and outcome, and the pull
  requests that ended without it.
- **Reports**: figures since the app's first read of GitHub. How the merged pull requests split
  by what the sweep recorded (its own merge, a hand-over, or neither), merges per week, what
  the sweep did, time to merge, the busiest repositories and the open backlog at each week's
  end. What the sweep did is counted from its own records, which can go back up to 28 days
  before that first read. A pull request that opened and ended between two reads may never be
  seen: it is then counted only there, when the sweep acted on it. The phone app reads the
  same sections from `/api/v1/reports`.
- **Runs**: every pass of the sweep with its outcome, and this app's own reads.
- **Newsletters**: each day's report as a page.
- **Lessons**: the sweep's lessons file, and the packages that needed more than a merge.
- **Recommendations**: what a scheduled survey proposed. The decisions it left for a person
  (the numbered sections of its open issues), the pull requests it opened that are still
  waiting, and how the earlier ones ended. Set `PRWATCH_RECOMMEND` to the survey's issue label,
  which is also the first part of its branch names (`<label>/...`).
  A decision shows what the sweep last answered about it (an action on the issue whose reason
  opens `rec-<section>`), and **Done** moves it to the processed list while its issue stays open;
  its page can put it back. A pass marks one done itself with an action `done` on the issue
  whose reason opens `rec-<section>`.
  Each decision opens on a page of its own with all the survey wrote, and has the Delegate button: the sweep is handed the issue's number and the key
  `rec-<section>`, and takes that section on at its next pass.

## Where the data comes from

| Source          | What                                                                      | Setting                                                                  |
| --------------- | ------------------------------------------------------------------------- | ------------------------------------------------------------------------ |
| GitHub REST API | open pull requests, their checks, how each ended, the lessons file        | `PRWATCH_OWNERS`, `PRWATCH_GITHUB_TOKEN_<OWNER>`, `PRWATCH_LESSONS_REPO` |
| VictoriaLogs    | one record per pass (what it did, its report) and the sweep's run records | `PRWATCH_LOGS_URL`, `PRWATCH_LOOP`                                       |

Each account needs its own token, named after it (`PRWATCH_GITHUB_TOKEN_ACME` for `acme`).
There is no shared default: GitHub answers a search of an account a token cannot see with no
results, so a borrowed token would read as "no open pull requests".

The pass record is one log line with `event` `pass`, an `id`, and `pass`, a JSON string:

```json
{
  "actions": [
    {
      "repo": "owner/name",
      "pr": 12,
      "action": "merged",
      "why": "one line",
      "package": "widget",
      "from": "1.0.0",
      "to": "1.1.0",
      "major": false,
      "verdict": "GREEN",
      "deploy": "what was checked after the merge"
    }
  ],
  "report": {
    "date": "2026-01-02",
    "headline": "one sentence",
    "needs_you": [],
    "majors": [],
    "handwritten": []
  }
}
```

Every action's `pr` is a whole number from 1 to 9999999; a record with any other is skipped.

An entry of `needs_you` has a `key`, a `title`, a `why`, a `url`, and `repo` and `pr` when it is
about one pull request. With `repo` and `pr` it gets a Delegate button only when its `url` is the
GitHub link of that same pull request or issue, or of a page under it such as `/checks`. An entry
keyed `rec-<issue>` or `rec-<issue>-<section>` names its issue in the key: it needs only `repo`,
and a GitHub `url`, when it has one, has to lead to that issue.

## Signed pass records

A pass record can carry a signature, and the app verifies it. Without these settings a record is
read as it always was.

| Setting                   | What                                                                     |
| ------------------------- | ------------------------------------------------------------------------ |
| `PRWATCH_PASS_KEY`        | the key shared with the sweep; two with a comma between while it changes |
| `PRWATCH_UNSIGNED_PASSES` | `accept` (the default) or `refuse` a record that carries no signature    |

A signed record has three more fields, all text:

- `sig_version`: `1`.
- `sig_time`: when it was signed, in whole seconds since 1970 (ten digits).
- `sig`: HMAC-SHA256 as 64 lowercase hexadecimal characters, over these bytes in UTF-8, with one
  line feed between the parts and none at the end:

```text
prwatch/pass/1
<id>
<sig_time>
<pass, exactly as the record's string holds it>
```

The key is used as it stands, as text: 32 or more letters, digits or `_ + / = -`. An `id` that is
signed is 1 to 64 letters, digits or hyphens.

With a key, a record is taken only when its signature fits, its version is known, and it was
signed in the last 28 days and no more than 10 minutes ahead of the app's clock. Its pass is dated
and ordered by `sig_time`, so a record that arrives again keeps its place and never becomes the
newest. Of two records with one `id`, the one signed last stays. A record that is not taken is
counted, the reason is logged, and the source shows as read in part. `refuse` without a key
stops the app at start-up, as does a key of another shape.

While there is a key, `/metrics` carries `prwatch_pass_records` with a `result` of `signed`,
`unsigned` or `refused`: the records in the last read, which goes back two days.

To switch it on:

1. Make one key (`openssl rand -hex 32`) and give it to the program that signs. The app takes its
   records as before. Check that a new record in the log store has the three fields.
2. Set `PRWATCH_PASS_KEY` here. After the next sweep `result="signed"` is 1 or more and
   `result="refused"` is 0. If records are refused, compare the two keys the same day: a later
   read does not go back to them.
3. When `result="unsigned"` is 0, after about two days, set `PRWATCH_UNSIGNED_PASSES=refuse`.
   Check that the next pass shows under **Needs you** and **Newsletters**.

To go back, undo the steps from the last to the first. To change the key, set
`PRWATCH_PASS_KEY=<new key>,<old key>` here, then the new key where records are signed, and two
days later take the old one out here.

## Pull requests for pushed branches

The one thing the app changes on GitHub, and off unless all three settings are there. A job
that can push a branch but cannot open a pull request leaves the branch; after each sweep the
app opens one against the default branch, titled with the first line of the branch's tip commit
message and carrying the rest of that message as its text.

| Setting                 | What                                                             |
| ----------------------- | ---------------------------------------------------------------- |
| `PRWATCH_OPEN_TOKEN`    | a token that may open pull requests; used for that one call only |
| `PRWATCH_OPEN_REPOS`    | the repositories to look in, comma-separated `owner/repo`        |
| `PRWATCH_OPEN_PREFIXES` | the branch name prefixes to look for, comma-separated (`fixes/`) |

Branches are read with the account's own read-only token, never the write token. A branch is
left alone when it has ever had a pull request (a closed one is not opened again), holds
nothing the default branch lacks, or its tip commit is over 7 days old. The commit message is
another program's text, so one that names its author's tooling (`generated by`,
`co-authored-by` and two vendor names, in any case), or whose first line is empty or over 120
characters, is refused. At most 3 are opened per sweep. Each branch opened, refused or failed is
one log line; none of it changes how the sweep is recorded.

While the three settings are there, `/metrics` also carries
`prwatch_open_last_success_timestamp_seconds`: when the opener last read every repository's
branches and failed at none (0 until it has).
Alert on its age. A refused commit message is not a failure.

## Alerts about the app itself

Sent to the phone app when Apple's push settings are there (`APNS_KEY_ID`, `APNS_TEAM_ID`,
`APNS_PRIVATE_KEY`, `APNS_TOPIC`), and to any channel in `APPRISE_URLS`:

- a run of the app crashed: at once, then quietly at most once a day until a run has worked;
- two runs in a row read nothing at all: once, until a run has worked;
- the same source has failed for three days: once, until it has worked.

One failed run that the next puts right sends nothing. An alert that arrived nowhere is
tried again at the next failure.

A phone that has not opened the app for 90 days is dropped at the next alert and registers again
when it is opened. `APNS_KEEP_DAYS` changes the number of days; `0` keeps every phone.
`python -m prwatch push-forget DEVICE` removes one phone: `DEVICE` is the start of its token, the
8 characters the log shows for each alert sent to it.

## Run it

```sh
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
export PRWATCH_OWNERS=acme PRWATCH_GITHUB_TOKEN_ACME=...
python -m prwatch sweep
python -m prwatch serve
python -m prwatch push-forget a1b2c3d4  # remove the one phone whose token starts with that
```

Sign-in is not part of the app: it is meant to sit behind a gateway that signs people in.
`serve` listens on this machine only (`127.0.0.1`). `PRWATCH_BIND` names another address, and the
container image sets it to `0.0.0.0`; anything but this machine needs that gateway in front.
The pages answer only to the host of `PRWATCH_PUBLIC_URL`, the names in `PRWATCH_ALLOWED_HOSTS`
(comma-separated) and localhost; with neither set any host is answered and a warning is logged.
`/health` and `/metrics` answer under any host; `/delegations` answers under those names only, so
the sweep reads it by the public name. A write a browser says came from another site is refused;
a request with no browser headers (a script) is not.
Built on [fieldkit](https://github.com/LukeEvansTech/fieldkit).
