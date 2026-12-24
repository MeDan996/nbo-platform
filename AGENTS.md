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
| 2. Exam taking | `/survival` "Survival mode", `/practice` | Working first version, core unchanged since 22 Sep |
| 3. Performance infographics | `/stats`, `/leaderboard`, `/u/<name>` | Working first version, core unchanged since 22 Sep |
| 4. Anti-cheating | rules in the exam, `/admin/integrity` | Working first version, core unchanged since 22 Sep |

"Unchanged" means the first commit already contained them. They are not empty: extend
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
2. Every change has tests: `uv run pytest` (431 pass, 2 skipped). GitHub runs them on push.
3. Every text a user sees goes into all three locale files. Edit the JSON files;
   `scripts/build_locales.py` is out of date.
4. A schema change needs an Alembic migration that works on Postgres with existing data.
5. Each fix or feature is recorded in the site's Issues panel by a migration. Copy a recent
   `*_ticket_*.py`. Open issues can be read through [docs/API.md](docs/API.md).
6. Pages must work on phones. Check changes to JavaScript in a real browser: several bugs
   were invisible to the server tests.
7. Never commit keys, tokens or passwords.

## 3. Module 1: question generation (EXISTS)

- **Editor:** true/false blocks, single and multiple choice, numeric, short and open
  answers; figures with captions; one language switch; AI translation; formatting toolbar.
- **Figures:** an image model translates labels or changes content, guided by words or by a
  drawing (`static/js/sketch.js`). Several image models can be configured.
- **Review:** authors send chosen languages for review; reviewers approve or return. Only
  approved questions reach practice sets.
- **Archive** (`/creative/archive`): past papers of any olympiad as templates. 579 IBO
  questions from 2013-2018, filed under eight sections, plus whatever has been imported.
- **Import** (`/creative/imports`): PDF, Word, Excel, CSV, JSON, Canvas exports, photos. AI
  proposes a plan and reads the questions; code matches keys, checks and finds duplicates;
  a reviewer approves. Design and decisions: [docs/IMPORT_PLAN.md](docs/IMPORT_PLAN.md).

Known gaps: no matching or ordering question type; imported translations of an existing
question are not recognised as duplicates; review error messages are in English only.

## 4. Module 2: exam taking

### EXISTS

`services/exam_engine.py`, `routers/survival.py`, `static/js/exam.js`, `models/attempt.py`,
`models/exam.py`.

- The server owns the deadline, the question order and the marking. Answers save
  automatically, are retried, and survive a lost connection.
- Exams have a window, a duration, attempts, rated or not, shuffling of questions and
  statements, allowed grades and schools, and enrolment.
- IBO partial-credit curve for true/false blocks (`services/scoring.py`).
- Practice sets are ordinary exams in `PRACTICE` mode, so they use the same engine.
- Stored for each answer: `seconds_spent`, `revision_count`, `flagged_for_review`,
  `answered_at`. Stored as events (`attempt_events`): start, resume, answer change, window
  blur and focus, tab hidden, copy, paste, context menu, full screen exit, network drop,
  submit; each with server time and IP address.

### Measurement errors to fix first

These were confirmed on 24 Dec by running or reading the code. Data collected before they
are fixed must not be used to judge anyone.

| # | Error | Where |
| --- | --- | --- |
| M1 | Time on a question is the **longest single visit**, not the total: two visits of 40 s and 50 s are stored as 50 s | `save_answer` takes `max()`; `exam.js` restarts its clock at each visit |
| M2 | An "answer change" event is written whenever an answer is saved, also when the student only moves to another question | `save_answer`, `show()` |
| M3 | Leaving the tab once counts as **two** focus losses (blur and tab hidden), so the limit of 5 is passed after three departures | `handle_event`, `exam.js` |
| M4 | Events do not say which question was on screen, and answer events do not say which statement or what was chosen | `exam.js`, `save_answer` |
| M5 | Events that fail to send are lost, unlike answers. Only server time is stored, so events that arrive late look as if they happened late | `sendEvent` |
| M6 | There is no "came back" event for a hidden tab and no activity signal, so time away and idle time cannot be computed | `exam.js` |
| M7 | The "require full screen" setting has no effect: the player never enters full screen | `exam.js` |
| M8 | Screen size and time zone columns are always empty: the browser never sends them | `start` in `survival.py` |

### GOAL

Record rich data about how an exam is taken, so that honest and dishonest sittings can be
told apart. The owner named: duration; time from first sight of a question to its answer;
how often a student goes back and forth on an attempted question; time between the
statements of a true/false block; how often the page is left; how activity and idleness are
spread over the exam. More metrics are welcome.

### PROPOSAL: telemetry, second version

One ordered stream for each attempt, written by the browser and sent in batches through the
same retry queue as answers.

```
exam_events: attempt_id, seq, kind, exam_question_id?, statement_id?, value?,
             client_ms (monotonic, since start), client_at, server_at, payload
unique (attempt_id, seq)          -- a repeated batch is harmless, a gap is visible
```

Kinds: `question_shown`, `question_left`, `statement_answered`, `statement_cleared`,
`text_changed` (length only), `page_hidden`, `page_visible`, `window_blur`, `window_focus`,
`activity` (one row for every 15 s that had input: counts of pointer, touch, scroll and key
events, never which keys), `copy`, `paste` (length only), `resize`, `offline`, `online`,
`photo_taken`, `photo_failed`, `submit`.

- Use `performance.now()` for intervals and the server's clock for anything that decides a
  result. The browser can lie: treat the stream as evidence, never as truth.
- Compute metrics from the stream after submission, into `attempt_metrics` and
  `answer_metrics` with a `metrics_version`, so that formulas can change and be run again.
- Expect 1,000 to 3,000 events for each sitting. Do not run rules on every event, as
  `handle_event` does now.

### PROPOSAL: metrics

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

- **Before an exam:** blocks a used-up attempt, a device that already sat the exam under
  another account, and too many accounts from an unknown address. School networks can be
  allowed. Every refusal is recorded, and an admin can grant an exception.
- **During and after:** rules raise flags with a severity: leaving often, pasting, changing
  networks, implausible pace, high score in a short time, shared device, matching wrong
  answers. The severities add up to a risk score from 0 to 100.
- **Review:** `/admin/integrity` lists flags; an admin sees one sitting with its events, and
  confirms, dismisses, voids or restores. **Nothing is voided automatically.** Keep this.

### Weak points

| # | Weak point |
| --- | --- |
| A1 | Thresholds are guesses; none was set on real data |
| A2 | Answer similarity counts shared wrong answers. In true/false questions two students who are both wrong **always** give the same answer, so hard exams produce coincidences. In a simulation of 200 statements and 300 students working independently, it flagged about 70 pairs, or about 4,900 on a harder paper. It needs an index that allows for difficulty |
| A3 | Similarity is computed at submission, only against those who submitted earlier. It should run once, after the exam closes |
| A4 | Adding severities counts related signals twice (leaving the page and time away are one behaviour) |
| A5 | One admin decides alone. No committee, no second opinion, no appeal |
| A6 | Pace rules use the time that M1 gets wrong |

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
  sat it. Rating follows the Codeforces method, applied when an exam is finalised.
- Leaderboard of the 100 best by rating, with a filter by school.
- Organisers see difficulty and discrimination for each question.

### Weak points

| # | Weak point |
| --- | --- |
| S1 | No comparison by **region**. Schools have a free-text region; a student whose school is not in the list has none |
| S2 | A student outside the first 100 does not see their position |
| S3 | Progress is shown in per cent, so an easier exam looks like improvement |
| S4 | Voiding a sitting does not remove it from topic accuracy or activity |
| S5 | Practice and exams are mixed in topic accuracy, and so is everyone's baseline |
| S6 | Exam statistics are computed again each time someone opens a result. This will be slow with many students |
| S7 | Public profiles show a student's accuracy by topic to anyone, without signing in |
| S8 | Time figures depend on M1 |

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

## 7. Order of work (PROPOSAL)

| Phase | Contents | Needs |
| --- | --- | --- |
| 0. Agree | The decisions in section 8; legal advice started | Owner |
| 1. Measure correctly | M1-M8, event stream, notice to students, load test | - |
| 2. Metrics | `attempt_metrics`, `answer_metrics`, a page to view one sitting as a timeline; silent run on real exams | 1 |
| 3. Standing and progress | Regions, "Where I stand", advice, S1-S8 | Regions; can run beside 1 and 2 |
| 4. Committee | Role, cases, two opinions, appeal, audit | 0 |
| 5. Photographs | Consent, capture, private storage, deletion | 0, 4 |
| 6. Flags from statistics | Comparison within the exam, families of signals, new similarity index, limits set on supervised exams | 2, 4 and data from real exams |

Measuring comes first because behaviour that was not recorded can never be recovered. Photographs
come after the committee, because nobody should be photographed before someone is
responsible for the pictures.

## 8. Decisions needed from the owner

1. Which exams are watched: official ones only (recommended), or practice too?
2. Is a camera compulsory? What happens to a student who has none or refuses?
3. How long are photographs and event data kept, and who deletes them?
4. Who sits on the committee, how many opinions decide, and how does a student appeal?
5. What do students and parents sign, and who checks the law?
6. Which regions and districts are used? Is it the school's region or the student's home?
7. What may other people see about a student: name, school, rank, topics?
8. How many students will sit at the same time? This sets the load test.
9. Can the first exams with new measurement be supervised in a room? They give the honest
   baseline that the statistics need.
