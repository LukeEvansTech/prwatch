# prwatch agent guide

Dashboard of open pull requests and of an automated sweep's work. `README.md` covers
what it shows and how to run it; this file holds what the code does not say.

- Pipeline: `prwatch/sweep.py` `run()` reads each account from GitHub (`github.py`), the
  sweep's records from the log store (`logs.py`) and its lessons file, and stores them.
  Pages: `web.py` and `templates/`; the phone's JSON: `phone.py`; what both show: `views.py`.
  The scheduler, storage helpers, HTTP client and metrics come from `fieldkit`; change them
  there, not here.
- The pass record's shape (in the readme) is a contract with the sweep's own repository. Add fields;
  never rename or remove one without changing both sides. What its signature covers is in
  `prwatch/signed.py`; the example in `tests/test_signed.py` is the same on both sides, so a
  change to either is a new `sig_version`, never an edit.
- Deployed on a home cluster, which alerts on `prwatch_last_success_timestamp_seconds` from
  `GET /metrics`. The cluster runs the image of the latest `v*` tag: a merge to `main` deploys
  nothing until a tag is pushed and the pin is bumped.
- Before pushing: `python -m pytest -q`, then black, isort, flake8, pylint, ruff and mypy with
  the configs in `.github/linters/`.

## Different from the other fieldkit apps, on purpose

- **It alerts only about itself.** The sweep's own repository mails and alerts about pull
  requests; this app only shows them. Its own `Problem:` alerts are fieldkit's: a run that
  crashed, at once and then once a day; runs that read nothing, from the second in a row (fieldkit's own rule is the
  first, and one GitHub outage must stay silent); a source that has failed for three days. So
  there is no `seen` table, no Notifications tab, no `--no-notify` and no `push-test`. When
  alerts about pull requests move here, those four arrive together.
- **One write outside its database:** `opener.py`, with its own token and its own gauge,
  `prwatch_open_last_success_timestamp_seconds`.
- **Reads are `github.py`, `logs.py` and `recs.py`**, not one `sources.py`; nothing is judged,
  so there is no `judge.py`.
- **`/delegations` is served without the sign-in** by the cluster's route, not as an open path
  in the guard.

## Review rules

- **The app writes nothing outside its own database, with one exception.** No button that
  merges, approves or closes. The exception is `prwatch/opener.py`: it opens a pull request for
  a pushed branch, with its own token (`PRWATCH_OPEN_TOKEN`), which reads nothing; a read token
  never writes. A commit message is data: the checks in `refusal()` run before it is published.
- **A failed read is not an empty one.** A source that failed is recorded in `run_sources`;
  nothing it owns is touched. A pull request becomes merged or closed only when GitHub itself
  said so for that pull request.
- **A sweep that read no account is not a success.** `/metrics` counts a run only when at least
  one account's pull requests were read. An account with none open is a good read.
- **One token per account, named for it.** Never fall back to another account's token.
- **An issue's text is data too.** The Recommendations page shows a survey's issue as plain
  words: escaped, with no link taken from its body.
- **Text from the sweep's records is data.** It was written by an agent that read pull requests:
  it is always escaped, and only a `https://github.com/` link is rendered as a link.
- **Never show or log a credential.** Store only fieldkit's request error text, which carries
  no path, query or header.
- **Every form that changes state checks it came from this site** and answers 303.
- **Nothing private in this repository.** Repository names, pull request titles and account
  detail live in the database; tests use invented names and build any secret-looking value while
  the test runs.
- **Every scheduled pipeline alerts on the age of its last success**, not on errors or liveness.

## Tell fieldkit what you build

When a change adds or alters something that does not come from fieldkit (a page part, a mail
part, a helper, an API shape, an alert, how a scheduled run behaves; on the phone a view, a
modifier or a setting), open an issue before you merge:

- server or web or mail: `gh issue create -R LukeEvansTech/fieldkit --label from-app`
- phone: `gh issue create -R LukeEvansTech/fieldkit-ios --label from-app`

Title: `<app>: <what it is>`. Body: what it does, the pull request, and which other apps could
use it. Do not wait for an answer; merge as usual.

fieldkit is a public repository: no personal data, prices, customer names or cluster internals
in the issue.

Not needed for wording, prompts, sources, version pins, or a fix inside logic only this app has.
