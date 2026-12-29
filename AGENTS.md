# NBO Platform: summary and roadmap for agents

Written 24 Dec 2026, against `master` `47da100`. For people, the same content is in
[docs/overview.html](docs/overview.html). The running log of work is
[docs/PROGRESS.md](docs/PROGRESS.md): read its "Start here" section before you begin.

Three kinds of statement appear below, and they are kept apart on purpose:
**EXISTS** (in the code now), **GOAL** (the owner asked for it) and **PROPOSAL** (suggested
here, not agreed). Do not build a proposal as if it were a decision.

## 1. What this is

A website for the national biology olympiad of Kyrgyzstan, in the format of the
International Biology Olympiad (IBO). Languages: Russian, Kyrgyz, English.

| Module | In the app | State |
| --- | --- | --- |
| 1. Question generation | `/creative` "Creative mode" | Mature. Nearly all work since October went here |
| 2. Exam taking | `/survival` "Survival mode", `/practice` | Working first version; measurement rebuilt on 24 Dec |
| 3. Performance infographics | `/stats`, `/leaderboard`, `/u/<name>` | Working first version, core unchanged since 22 Sep |
| 4. Anti-cheating | rules in the exam, `/admin/integrity` | Working first version, core unchanged since 22 Sep |

"Unchanged" means that the first commit already contained them. They are not empty: extend
them, do not start again.

## 2. How it is built

- Python 3.11, FastAPI, SQLAlchemy 2, Alembic, Jinja2 templates, plain JavaScript and one
  stylesheet. No front-end build step. PostgreSQL in production; SQLite in tests.
- `app/models` tables, `app/routers` pages, `app/services` logic, `app/templates`,
  `app/static`, `app/locales/{en,ru,ky}.json` texts, `alembic/versions` migrations, `tests`.
- Roles: participant < author < reviewer < admin. There is no committee role.
- Hosting: Railway, one web service and one Postgres for each of `production` (deploys from
  `master`) and `dev` (deploys from `dev`, orange banner). See
  [docs/ENVIRONMENTS.md](docs/ENVIRONMENTS.md).
- AI: Azure OpenAI only, always through `app/services/llm.py`.
- Background work: threads in the web process that take rows from a table under a lease
  (`app/services/imports/worker.py`). Reuse that pattern.

### Rules for working here

1. Work on `dev`. `master` receives only merges from `dev`, and only when the owner says
   "promote".
2. Every change has tests: `uv run pytest` (762 pass, 2 skipped). GitHub runs them on push.
3. Every text a user sees goes into all three locale files. Edit the JSON files;
   `scripts/build_locales.py` is out of date.
4. A schema change needs an Alembic migration that works on Postgres with existing data.
5. Each fix or feature is recorded in the site's Issues panel by a migration. Copy a recent
   `*_ticket_*.py`. Open issues can be read through [docs/API.md](docs/API.md).
6. Pages must work on phones. Check changes to JavaScript in a real browser: several bugs
   were invisible to the server tests.
7. Never commit keys, tokens or passwords.
8. Before you suggest an issue to work on next, explain to the owner briefly what it is, how it
   would be done and why.

## 3. Module 1: question generation (EXISTS)

- **Editor:** true/false blocks, single and multiple choice, numeric, short and open
  answers; figures with captions; one language switch; AI translation; formatting toolbar.
- **Figures:** an image model translates labels or changes content, guided by words or by a
  drawing (`static/js/sketch.js`). Several image models can be configured.
- **Review:** authors send chosen languages for review; reviewers approve or return. Only
  approved questions reach practice sets, and only if a reviewer has also **opened them for
  practice** (`Question.open_for_practice`, closed by default, `services/practice_pool.py`).
  Any query that offers questions to students must use `practice_pool.OFFERED`.
- **Reserved questions** (`services/reserved.py`): a question on a non-practice paper, drafts
  included, is seen only by admins, the exam's creator, people named for the exam (`ExamHelper`)
  and its author, until the exam is over and an admin releases it (`/admin/exams/<id>/reserved`).
  Every query that shows questions to staff must contain `reserved.visible_to(user)`; every page
  about one question must call `reserved.open_question`; after any change to an exam or its paper
  call `reserved.paper_changed`. `tests/test_reserved.py` walks over every route. Openings are in
  `audit_logs` (`reserved_opened`), once per person, thing and day.
- **Ready to publish** (`services/readiness.py`, #76): `check(db, exam)` returns what blocks
  publishing and what only warns; the texts are `ready.<kind>`. Every way to publish an exam must
  call it. It never closes an exam that is open or scheduled. `Exam.languages` says in which
  languages a paper must be complete (empty: all). Problem texts never contain text of a question:
  people who may not open it read them. `key_problems` is also used when a question is approved.
- **Preview** (`/creative/exams/<id>/preview`): the student's templates and scripts without a
  sitting. `static/js/preview.js` answers in place of the server: if `exam.js` gets a new request or
  a new use of `NBO_STORE`, add it there. Only for staff who work on the exam.
- **Archive** (`/creative/archive`): past papers of any olympiad as templates. 579 IBO
  questions from 2013-2018, filed under eight sections, plus whatever has been imported.
- **Import** (`/creative/imports`): PDF, Word, Excel, CSV, JSON, Canvas exports, photos. AI
  proposes a plan and reads the questions; code matches keys, checks and finds duplicates;
  a reviewer approves. Design and decisions: [docs/IMPORT_PLAN.md](docs/IMPORT_PLAN.md).

Known gaps: **the editor has no field for the right answer of numeric and short-text questions, so
they cannot be approved**; no page to mark open answers (#88); no matching or ordering question type; imported translations of an existing
question are not recognised as duplicates; review error messages are in English only.

## 4. Module 2: exam taking

### EXISTS

`services/exam_engine.py`, `routers/survival.py`, `static/js/exam.js`, `models/attempt.py`,
`models/exam.py`.

- The server owns the deadline, the question order and the marking. Answers save
  automatically, are retried, and survive a lost connection.
- **Submitting only closes the sitting.** `services/marking.py` marks it in the background and
  raises flags; an empty `Attempt.graded_at` on a finished sitting means "still to be marked".
  Practice is marked at once, and a page that needs the marks earlier calls
  `exam_engine.mark_attempt`. Figures must use `stats.MARKED`, or a waiting sitting counts as 0.
  Never add work to `submit_attempt`.
- **Closing an exam** is a job (`services/closing.py`, table `exam_closings`): sweep, mark,
  rank, rate, statistics, compare answers. Each step can be repeated. The same thread brings ranks and
  statistics up to date when an exam is over or a sitting is voided. **Pages only read**
  `stats.stored_statistics`; never compute figures of a whole exam in a page.
- **The exam paper** (`services/paper.py`) is prepared once for all students and kept in memory
  for a minute. `questions` goes only to a signed-in student with a running attempt
  (`/survival/attempt/<id>/paper`, never stored on the way); `exam-paper.js` puts in the
  student's order and answers. **Owner's decision, 26 Dec: students must not be able to download
  a paper, not before the start and not as a locked file.** Do not bring that back.
  **Never put the right answers into `_paper_question.html` or `_paper_statement.html`**
  (`tests/test_paper.py` checks it). `reviewed` contains them: only where results are released.
- **Saving** (`services/saving.py`, `POST /survival/attempt/<id>/sync`): one request carries
  changed answers and events and brings back the clock. It goes at once when an answer changes,
  otherwise about every 30 s. It runs hundreds of times a second: it reads only the rows it needs,
  a test limits it to 5 queries, and nothing slow may be added to it. An answer is confirmed only
  after the commit. `save_page` and `save_seq` keep a late request from undoing a newer answer.
  A request without an answer carries `X-NBO-Can-Wait` and is turned away first when the site is
  full (`app/gate.py`). The old addresses (`/answer`, `/events`, `/event`, `/state`) stay for pages
  opened before; the load test checks the stored answers through `/state`.
- **Control panel** (`/admin/exams/<id>/live`, `routers/live.py`, `services/control.py`, guide in
  [docs/EXAM_DAY.md](docs/EXAM_DAY.md)): extra time for a student, a school or all; reopening;
  announcements; live numbers. Extra time and announcements reach students with the answer to `/sync`.
  `ExamExtraTime` says who gets time, `Attempt.extra_minutes` what is in the deadline already.
  Read the top of `control.py` before you change the order of its locks. `Exam.latest_end` holds
  the results back while somebody is writing: call `set_latest_end` when a deadline changes.
- **Start and end** (issue #68): before `opens_at` the exam page is a waiting page
  (`static/js/waiting.js`) that starts the exam by itself, each student after their own delay
  (`exam_engine.own_delay`, `Exam.start_spread`). Whoever starts until `Exam.join_until` gets
  `Exam.full_time`, also beyond `closes_at`; `results_released` waits for them. Waiting pages may
  ask only `/survival/<slug>/clock`, which is kept in memory.
- What counts is when a request **reached the site** (`gate.arrived`), not when its turn came.
  `closing.sweep_next` closes sittings 90 s after their end if their page did not.
- **Several copies** (#67, [docs/SCALING.md](docs/SCALING.md)): `NBO_ROLE` is `all` (default), `web`
  or `worker`; `services/background.py` starts what belongs to each. `settings.closing_workers` and
  its like do not depend on the role. Not yet tried on Railway.
- Memory of a process may hold only what can be some seconds old in another copy; add new caches to
  the table in SCALING.md. `wake()` and `paper.forget()` reach only their own process. Files go into
  the database, never on disk.
- Migrations and starting data run in `app/release.py` under a lock. The version before still runs
  on the new tables: only add columns, and drop old ones one version later.
- PgBouncer runs in transaction mode: no session locks, `SET`, `LISTEN` or temporary tables; only
  `pg_advisory_xact_lock`. After a change to starting, stopping or background work run
  `python -m loadtest --copies 4 --stop-copies ...` (docs/LOADTEST.md).
- A password check takes 64 MB: `gate.PASSWORDS_AT_ONCE` keeps a rush from using up the memory.
- `services/presence.py`: requests leave a note in memory, a thread writes them every 15 s
  (`attempt_presence`, `site_minutes`) and raises alerts. Never write such things in `/sync`.
- A page whose clock runs out submits with `by_time`; the server may answer that there is time left.
- **Try SQL on Postgres**: `NBO_TEST_POSTGRES=postgresql://user:password@host/postgres uv run pytest`
  runs every test there (about twice as slow); GitHub does both. Races between requests still have
  to be tried by hand. Extra time once passed all tests on SQLite and failed on Postgres.
- **Unsent answers stay on the device** (`static/js/exam-store.js`, localStorage, one entry per
  student, attempt and page load) until the server confirms them, and are put back after a reload.
  Never store questions there. An answer is put back only if the server's last change
  (`save_page`, `save_seq`) is one it was built on; otherwise the server's stays and the student
  is told. Rules: `tests/exam_store.test.js`.
- An answer entry without `response` carries only time and must never touch the answer.
- **Submitting is a request the page repeats** until the server confirms it, so `/submit` must stay
  harmless when repeated. Only what reaches the server before the deadline counts, by the
  server's clock; a grace period would be the owner's decision.
- Many people do the same thing in the same moment. Never look for a row and then insert it:
  use `on_conflict_do_nothing` (`anticheat._add_if_new`) or lock a row first. On Postgres do not
  trust `rowcount` after it; use `.returning(...)`.
- Exams have a window, a duration, attempts, rated or not, shuffling of questions and
  statements, allowed grades and schools, and enrolment.
- IBO partial-credit curve for true/false blocks (`services/scoring.py`).
- Practice sets are ordinary exams in `PRACTICE` mode, so they use the same engine.
- Stored for each answer: `seconds_spent` (total over all visits, only while the page is
  visible), `revision_count`, `flagged_for_review`, `answered_at`.
- **Event stream** (`services/telemetry.py`, table `attempt_events`): the player numbers its
  events, times them from the start of the attempt, and sends them in batches to
  `/survival/attempt/<id>/sync` until they arrive. `(attempt_id, page_id, seq)` is unique,
  so a repeat is harmless. `at` is when the server heard of an event, `client_ms` when it
  happened. Events that were not sent travel with the submission.
- Kinds: page opened, closed, hidden, visible; window blur and focus; question shown and
  left; statement answered and cleared; text changed (length only); activity (counts of
  pointer, touch, scroll and keys in each 15 s, never which keys); copy, paste (length
  only); resize; full screen; network lost and back. The server adds start, resume, submit
  and every change of an answer with before and after.
- **Practice sets do not keep** the detailed kinds (`DETAIL_KINDS`), until the owner decides
  which exams are watched (issue #57).
- `anticheat.departures()` turns the stream into (left, returned) pairs: one tab switch is
  one departure, and a reload within 10 s is none.
- Students see what is recorded before they start (`survival.recorded_notice`). **Change that
  text whenever you record something new.**

### Measurement errors M1-M8: fixed on 24 Dec

Total time instead of the longest visit (M1), changes only when an answer changed (M2), one
departure counted once (M3), events with question and statement (M4), retried events with
their own time (M5), return and activity signals (M6), working full screen (M7), screen and
time zone (M8). Migration `b9d0e1f2a3c4`. **Attempts from before it have wrong times and
departures: do not use them to judge anyone or to set limits.** They have no events with a
`client_ms`.

**Load test:** `python -m loadtest` ([docs/LOADTEST.md](docs/LOADTEST.md)). Run it after any change
to exam taking and compare with [the baseline](docs/loadtest/2026-12-25-baseline.md): one process
carries fewer than 1,000 students. `app/gate.py` lets in only as many requests as there are
database connections; never open a second session inside a request.

### GOAL

Record rich data about how an exam is taken, so that honest and dishonest sittings can be
told apart. The owner named: duration; time from first sight of a question to its answer;
how often a student goes back and forth on an attempted question; time between the
statements of a true/false block; how often the page is left; how activity and idleness are
spread over the exam. More metrics are welcome.

### From events to measures (EXISTS)

- `services/exam_metrics.py` turns the stream into measures: `measure` is a pure function,
  stored in `attempt_metrics` (a summary, and one entry for each question) by a thread that
  picks up sittings 10 minutes after they end. Practice is left out.
- **Change a formula: raise `VERSION`**, and every sitting is computed again. Check it against
  the sitting worked out by hand in `tests/test_exam_metrics.py`.
- Pages for admins (`routers/sittings.py`): `/admin/exams/<id>/sittings` lists **every** student
  of an exam and picks a random one; `/admin/attempt/<id>/timeline` draws the sitting and shows
  each measure beside the middle value of others and an innocent explanation.
- The browser can lie: treat the stream as evidence, never as truth.
- Measured on Postgres: 30 sittings of 1,350 events in 1.2 s, about 13 minutes for 20,000.
- Still to come: comparison question by question and flags (#85), photographs in the timeline.

### What the measures point to

Computed now, except the comparison with other exams, hard against easy questions, and
networks or accounts.

The last column matters as much as the first: every signal has an honest explanation.

| Metric | Points to | Honest explanation |
| --- | --- | --- |
| Time from first sight to first answer, compared with the length of the text | Answered faster than it can be read | Knows the question, or guesses |
| Active time on a question compared with others at the same difficulty | Same time for easy and hard questions | Steady pace by habit |
| Visits, returns, and answers changed (wrong to right, right to wrong) | No return to anything, or a burst of corrections | Confident, or checking at the end |
| Gaps between statements and how regular they are | Four statements ticked at an even rhythm, as if copied | Decided first, then ticked |
| Time away, number and length of departures | Looking things up | A message, a weak phone, a parent |
| **Leave, return, answer:** share of answers given soon after a return, and how often they are right compared with other answers | The most direct sign of outside help inside one device | Few cases prove nothing |
| Shape of activity: share of the exam in which 90% of the work was done, longest idle stretch | Works for 5 minutes, idle for 55 | Finished early and waited; walked away |
| Result compared with the student's own practice and earlier exams | Sudden jump | Studied hard |
| Hard questions right while easy ones are wrong | Does not fit how people answer | Uneven knowledge |
| Pasting into answers, copying question text | Text from elsewhere | Moving own text about |
| Two networks or devices, several accounts on one device | Someone else is answering | Phone changing network, family computer |

Limits to state openly: a **second device** cannot be seen by any of this, and it is the
easiest way to use an LLM. Timing and photographs only make it harder and leave traces.

## 5. Module 4: anti-cheating

### EXISTS

`services/anticheat.py`, `models/security.py`, `routers/admin.py`, `static/js/fingerprint.js`.

- **Before an exam:** refuses an account only for its own reasons (attempts used up, not
  enrolled, banned) or because an admin blocked an address by hand. **Never refuse by address
  or device:** mobile networks and schools share addresses, and phones of one model have the
  same fingerprint. `Attempt.browser_mark` is the hash of a random cookie and identifies the
  very same browser; a second student in it confirms who they are and is flagged for review.
  Every refusal is recorded, and an admin can grant an exception.
- **During and after:** rules raise flags with a severity: leaving often, pasting, changing
  networks, implausible pace, high score in a short time, shared browser, answers
  that agree more than expected. The severities add up to a risk score from 0 to 100.
- **Same answers** (`services/similarity.py` arithmetic, `services/comparing.py` reading and flags):
  the last step of closing. The limit follows from the number of pairs. After any change run
  `python -m loadtest.similarity` and compare with
  [the report](docs/loadtest/2026-12-26-similarity.md). It finds many copies of 30 or more whole
  questions in true/false papers; it cannot find 30 single statements, right answers copied by
  strong students, or one paper shared by more than about 3% of students. Rule `same_answers`: one
  flag per pair, on the later sitting. Old `answer_similarity` flags are kept but unreliable. A
  shared school or network only lowers the limit; it is never a sign by itself.
- **Review:** `/admin/integrity` lists flags; an admin sees one sitting with its events, and
  confirms, dismisses, voids or restores. **Nothing is voided automatically.** Keep this.

### Weak points

| # | Weak point |
| --- | --- |
| A1 | Thresholds are guesses; none was set on real data |
| A2 | Settled by #84: similarity allows for ability, difficulty and what many students share |
| A3 | Settled by #84: every pair of 20,000 sittings is compared, after the results are ready |
| A4 | Adding severities counts related signals twice (leaving the page and time away are one behaviour) |
| A5 | One admin decides alone. No committee, no second opinion, no appeal |
| A6 | The pace rule uses the total time on a question since M1 was fixed; its limit of 4 s was never checked |

### GOAL

- Analyse the metrics statistically and flag the students most likely to be cheating.
- Take about 10 photographs with the front camera at semi-random moments of an exam, on
  computers and phones.
- A committee judges flagged students, using the photographs.

### PROPOSAL: from metrics to a decision

1. Compare each student with others **on the same exam**, question by question, not with
   fixed limits. Use robust measures (median and spread) and adjust for difficulty.
2. Group signals into families (pace, time away, activity shape, answer pattern, identity,
   camera) and take at most one contribution from each, which settles A4.
3. Show the committee the evidence and the honest explanations, not only a number. Call it
   "priority for review", not "probability of cheating": without known cases there is no
   honest probability.
4. Set limits by the number of cases the committee can review, and measure false alarms on
   supervised exams, where cheating is unlikely.
5. Begin in silence: collect and compute for one or two exams without showing flags.

### PROPOSAL: photographs

- Ask for the camera before the start, with a test picture. Divide the exam into 10 equal
  parts and take one photograph at a random moment in each. The server sets the moments and
  does not reveal them.
- Record a missing photograph with its reason. A missing photograph is not a violation:
  permission, old phones, and browsers inside Telegram or Instagram will fail for honest
  students. Decide in advance what then happens.
- About 640 px JPEG, 50 KB: 10 photographs from 1,000 students are about 500 MB for one
  exam. Keep them in private object storage, **not in Postgres**.
- People judge the photographs. Do not add face recognition or automatic "suspicious face"
  scores: they err more for some groups, and biometric data has stricter rules.

### PROPOSAL: committee

New role `committee`; assigned cases; the student's name hidden at first; two independent
opinions and a third if they differ; written reason; the student can answer before a
decision; an appeal; everything in `audit_logs`. Only the committee can open photographs,
and each opening is logged.

### Rules for every anti-cheat change

- A flag is a reason to look, never a verdict. No automatic voiding, banning or public mark.
- **The participants are mostly minors.** Before any photograph is taken: legal advice on
  Kyrgyz law, consent of parents and students, a clear notice, a way to sit the exam without
  a camera, a deletion date, and a list of who can see what. This is a condition, not a
  detail.
- Never record keystrokes, typed text beyond the answer, sound, video or other tabs.
- Tell students what is recorded. It is fair, and it deters.

## 6. Module 3: performance infographics

### EXISTS

`services/stats.py`, `services/rating.py`, `models/analytics.py`, `routers/userstats.py`.

- A student sees rating and its history, results over time, accuracy for each topic against
  everyone, strongest and weakest topics (with enough data only), a calendar of activity,
  and the questions they most often get wrong.
- Results show marks, rank, percentile, distribution, and each topic against the others who
  sat it. Rating follows the Codeforces method, applied when an exam is closed.
- Leaderboard of the 100 best by rating, with a filter by school.
- Organisers see difficulty and discrimination for each question.

- **A student's figures are not stored** (#79). Marking writes what one sitting says about each topic
  (`attempt_topics`, `Attempt.questions_answered`, `stats.record_topics`); pages add up the sittings
  that count now: marked, not voided, results published. Never add running totals per student.
- Every query that shows a student something derived from marks must use `stats._results_of` or
  `stats.hidden_exams`, or unpublished results leak. Exams and practice are never added up.
- After a change to what `record_topics` counts, set `attempts.questions_answered` to NULL: the
  marking thread computes those sittings again. Times of sittings begun before 25 Dec 2026
  (`stats.TIMES_RIGHT_SINCE`) are left out of averages. `topic_mastery`, `daily_activity` and
  `users.streak_days` are unused; drop them in a later migration.

### Weak points

| # | Weak point |
| --- | --- |
| S1 | No comparison by **region**. Schools have a free-text region; a student whose school is not in the list has none |
| S2 | A student outside the first 100 does not see their position |
| S3 | Progress is shown in per cent, so an easier exam looks like improvement |
| S4-S6 | Settled by #63 and #79 |
| S7 | Decided on 29 Dec (#80): results by topic are public, but only the **username** is shown, never name, school or grade. Admins see names (`user_chip(..., names=True)`) |
| S8 | Settled by #79 |
| S9 | Closing a rated exam before its results are published changes the rating at once, which hints at the result |

### GOAL

Students see how they stand among schoolmates, in their region and overall; which topics are
weak and what to improve; and how they progress.

### PROPOSAL

- A list of regions and districts, and a region for each school and student. Everything else
  here depends on it.
- One page "Where I stand": position and distribution in school, region and country. Hide a
  group of fewer than 5 students, because it would reveal individuals.
- Advice, not only charts: the weakest topics, how sure that is, and a practice set to start
  with one press.
- Progress adjusted for difficulty, for example a Rasch model over shared questions.
- Compute group figures when an exam closes, and store them.
- Show each student only their own details; let them choose what is public.

## 7. Rounds, plan and open decisions

Given by the owner on 24 Dec: four rounds, all students from Kyrgyzstan. **Round 1: up to
20,000 at the same time. Round 2: up to 10,000. Round 3: at most 100. Final: 25.**

Design everything in modules 2 to 4 for 20,000 simultaneous students: no work at submission or
on a result page that grows with the number of students, no loading of all sittings into
memory, no limit by address or device that refuses honest students.

[docs/PLAN.md](docs/PLAN.md) has the measurements, the order of work and the task list. The
tasks are issues #56 to #95 in the production Issues panel. Take the lowest-numbered one
whose "Do first" issues are done; set it to "working on" and later to "done" through a
migration that matches it by number **and** wording. Issues #56 to #59 are decisions for the owner:
do not answer them yourself.
