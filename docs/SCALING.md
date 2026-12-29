# Several copies of the site

For the owner. One copy of the site carries roughly 1,000 students, and if it stops, the exam
stops for everybody. This page says how to run several copies on the day of a large exam and how to
go back. **Today nothing has to be changed**: without the settings below the site works as before.

The steps in Railway were written without access to it. Names of buttons may differ, so "look for"
means what it says. **Try all of it in `dev` first**, and with a load test, before production.

## How it is divided

| Part | What it does | How many |
| --- | --- | --- |
| Web service | Shows the pages, saves answers | One normally, several for an exam |
| Background service | Marks and closes exams, reads imports, sends alerts. Shows no pages | One |
| Database | Everything is kept here, nothing in the copies | One |
| PgBouncer | Stands before the database and shares out its connections | One, from about 8 copies on |

Any copy can answer any request. If one stops, the pages of the students try again and reach
another one.

## How many copies

**An estimate until the test on Railway.** It is reckoned from what was measured on one small shared
computer ([saving](loadtest/2026-12-26-saving.md), [start](loadtest/2026-12-29-rush.md),
[several copies](loadtest/2026-12-29-copies.md)), for an exam of 3 hours with 50 questions. In half the
time students save twice as often: then take twice as many.

| Students at once | Web copies | `NBO_REQUEST_SLOTS` | PgBouncer | Spread the starts over |
| --- | --- | --- | --- | --- |
| up to 500 | 2 (one would do; the second is for safety) | 30 | no | 60 s |
| 2,000 | 3 | 8 | no | 60 s |
| 5,000 | 5 | 8 | no | 2 minutes |
| 10,000 | 8 | 8 | yes | 3 minutes |
| 20,000 | 15 | 8 | yes | 3 to 5 minutes |

- More copies do not help if the **database** is too small. Whether one database carries 20,000
  students is not known yet.
- The number of copies Railway allows depends on the plan. Look it up.
- **Cost of an exam day: NOT KNOWN.** To be filled in after the test in `dev` from the usage page of
  Railway: ______ for each copy and hour, ______ for the database, ______ for the whole day.

## Settings

Variables of a service in Railway.

| Variable | Web service | Background service |
| --- | --- | --- |
| `NBO_ROLE` | `web` | `worker` |
| `NBO_COPIES` | the number of copies, for a warning in the log | leave out |
| `NBO_REQUEST_SLOTS` | see the table above | leave out |
| `NBO_MIGRATE_ON_START` | `false` | leave out: whoever comes first does the work, the other waits |
| `NBO_DATABASE_POOLER` | `true` only if `NBO_DATABASE_URL` is the address of PgBouncer | leave out |
| `RAILWAY_DEPLOYMENT_DRAINING_SECONDS` | `30` | `30` |
| `NBO_DATABASE_URL` | the database, or PgBouncer | the database itself |
| All others (`NBO_SECRET_KEY`, `AZURE_...`, `NBO_ALERT_...`, `NBO_TRUSTED_PROXY_HOPS`, `NBO_ENV_LABEL`) | as they are | **the same values** |

One web copy opens at most `NBO_REQUEST_SLOTS` + 2 connections to the database, the background
service 10, the old single service 38. Postgres usually allows 100, of which 97 can be used. While a
new version replaces the old one, both are there and need twice as many.

By Railway's documentation, a service gets no time to finish when it is told to stop, unless the
draining time is set. Without it no answer is lost, but some requests break and are repeated.

## Setting it up, once

Not on the day of an exam. The order matters: the background service first, or nobody marks exams.

1. **Background service.** In the project add a service from the same GitHub repository and the same
   branch as the web service. Copy its variables, then set those of the table. Use the same start
   command and the same health check (`/healthz`) as the web service. It needs no public address.
2. Look at its log: `NBO platform ready` or `Application startup complete`, and no error. It and the
   old service can work side by side without harm.
3. **Pre-deploy command.** In the settings of the **web service** look for "Pre-deploy command" (near the start
   command) and enter `python -m app.release`. Deploy, and look for "The database is ready for this version of
   the site." in its log.
4. **Web service.** Set `NBO_ROLE=web`, `NBO_MIGRATE_ON_START=false` and the draining time.
5. Check: open the site, sign in, sit a small exam in `dev`, hand it in. It has to be marked within
   about 10 seconds. Close the exam: that has to work within a minute.

From then on both services are deployed with each new version. If a web copy stops with "The database
is older than this version of the site", the pre-deploy command did not run.

### PgBouncer

Look in the Postgres service for "Connection pooling" (Railway's guide names Database, Config, Connection
Pooling, "Add PgBouncer"). Choose **transaction** mode and set:

- pool size: 40 to begin with (a guess, to be tried in the load test). It has to stay well below the limit of the database (100);
- client connections (`max_client_conn`): at least copies x (`NBO_REQUEST_SLOTS` + 2), doubled for a
  new version: 300 for 15 copies with 8 slots.

Then, in the web service and in one step, set `NBO_DATABASE_URL` to the private address of PgBouncer **and**
`NBO_DATABASE_POOLER=true`. The address alone gives errors. The background service stays with the
database itself.

## Before an exam

1. A week before: a load test in `dev` or in an environment of its own ([LOADTEST.md](LOADTEST.md)).
2. The day before: **no new versions any more**, until the last result is out.
3. At least two hours before the start, before students sign in: set `NBO_REQUEST_SLOTS`, `NBO_COPIES` and
   the number of copies (look for "Replicas" or "Scale" in the settings of the web service).
4. Check: the page of the deployment shows all copies running; the log of none of them has a warning
   about database connections; you can sign in; the control panel of the exam opens.
5. Set "Spread the starts over" for the exam ([EXAM_DAY.md](EXAM_DAY.md)).

**During the exam change nothing.** A changed variable starts all copies again. If a copy
stops by itself, Railway should start it again, and students notice a pause of seconds at most.

If the control panel says that the background service is not running: answers are safe, but nothing is marked
and exams do not close. Start that service again. Nothing is lost by the wait.

## After the exam

1. Wait until the exam is closed and the results are there.
2. Set the number of copies back to 1 and `NBO_COPIES` to 1. The background service stays.
3. Write down the cost of the day from the usage page.

## Going back to one service

1. In the web service remove `NBO_ROLE`, `NBO_COPIES`, `NBO_REQUEST_SLOTS`, `NBO_MIGRATE_ON_START`,
   `NBO_DATABASE_POOLER`, and set `NBO_DATABASE_URL` back to the database. Set the copies to 1.
2. When it runs, remove the background service, and then PgBouncer.

## To be verified on Railway

Nobody has tried these yet. Tick them off in `dev`:

- [ ] Several copies start together, and the site answers.
- [ ] Stopping a copy: the log says "Application shutdown complete". If not, the start command does not
      pass the signal on; and the draining time has to be set.
- [ ] Whether a change of the number of copies starts the running copies again.
- [ ] How long a new copy takes until it gets students.
- [ ] The limit of connections: `SHOW max_connections;` in the database.
- [ ] Administration, Networks shows real addresses, also with several copies.
- [ ] Load test with the number of students of the round, stopping one copy in the middle. No answer lost.
- [ ] What it cost.

Only after that is issue #67 done.

## For developers

- **What a process does** is started in `app/services/background.py`. `settings.closing_workers` and
  the like do not depend on the role: in a web copy they still mean "somebody else does it".
- **Tables:** `app/release.py`. Without `NBO_MIGRATE_ON_START=false` each copy migrates when it starts; a lock
  makes them take turns. With `false`, a copy refuses an older database and accepts a newer one.
- **A migration must not break the version before it**, which runs until the new one is up, and again after
  a step back. Add a column with a default or empty; stop using a column in one version and drop it in the next;
  never rename; do not lock a large table for long.
- **PgBouncer:** no prepared statements, no `SET`, no `LISTEN`, no session locks (`pg_advisory_lock`),
  no temporary tables. Transaction locks (`pg_advisory_xact_lock`) and `FOR UPDATE` are fine.
- **Memory of a process** may hold only what can be some seconds old elsewhere:

| What | Where | How old in another copy |
| --- | --- | --- |
| Questions of an exam, list | `paper._outlines` | 5 s; read again if a student has a question that is missing |
| Questions as HTML, review | `paper._papers` | text up to 60 s; a new or removed question 5 s |
| Announcements | `control._notices` | 10 s |
| Opening time for waiting pages | `exam_engine._openings` | 10 s; the start itself asks the database |
| Numbers of the control panel | `control._numbers` | 5 s |
| Everybody's figures by topic | `stats._baseline` | 5 minutes |
| Pictures | `media._kept` | never changes: a new picture has a new address |
| Notes about requests | `presence._seen`, `_counts` | written every 15 s and when a copy stops; lost if it is killed |
| Sittings that could not be marked | `marking._failed` | each process tries for itself |
| `wake()` of the workers | `marking`, `closing`, `imports/worker` | not heard in another process: up to 5, 15 and 5 s later |
| Places for requests and passwords | `gate.py` | meant for each process |
| Locks of threads | `paper`, `control`, `media`, `presence` | only save work; nothing is right because of them |

- Files go into the database, never on the disk of a copy. `UPLOAD_DIR` is only read, for old files.
