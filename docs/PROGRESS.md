# NBO Platform: progress summary

Written 29 Nov 2026 to keep the state of the project after a long working session.
For how releases work, see [ENVIRONMENTS.md](ENVIRONMENTS.md); for how the archive is
organised, see [ARCHIVE_SECTIONS.md](ARCHIVE_SECTIONS.md).

## Start here (updated 24 Dec 2026)

This section is current. The sections below it date from 29 Nov, and their commit,
issue, test and migration figures are out of date.

**Summary and roadmap** of the four modules: [AGENTS.md](../AGENTS.md) for agents,
[overview.html](overview.html) for people. Update both when a module changes. The rounds
(20,000, 10,000, 100 and 25 students), the order of work and the task list (issues #56 to
#95 in production) are in [PLAN.md](PLAN.md).

**State**

- Production (`master`, `1a0653a`, promoted 29 Dec) has everything built so far. The open
  issues are the plan, #56 to #95. `dev` has issues 67 (code), 68, 76 (half), 79 and 80 on top.
- Translation calls an Azure OpenAI deployment. All model calls go through
  `app/services/llm.py`; new features that need a model should use it too. The
  owner chose Azure OpenAI over Claude on 13 Dec.
- The button is off unless `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_ENDPOINT` (ends in
  `/openai/v1`) and `AZURE_OPENAI_DEPLOYMENT` are set on the Railway service. Dev has
  them and a real translation worked there. Production got them after it was promoted
  and was redeployed; nobody has confirmed the button there yet.
- Editing figure pictures needs `AZURE_IMAGE_ENDPOINT` and `AZURE_IMAGE_DEPLOYMENT`,
  plus `AZURE_IMAGE_API_KEY` or a service principal. The image model translates badly
  on its own, so the text model reads and translates the labels first
  (`app/services/figure_edit.py`). It redraws the whole picture and can drop small
  details (it lost a panel number once): authors should compare before keeping.
- Fixes marked Done by a migration get their date when the site next starts, so new
  migrations only need to set the status.
- API tokens (Administration, API tokens) let a script or assistant read the issues
  list and, if allowed, report issues and change their status. See [API.md](API.md).
  In
  production since 23 Dec (`828e92e`).
- The archive holds papers of any olympiad, and question banks can be imported into it
  (`/creative/imports`): all four stages of [IMPORT_PLAN.md](IMPORT_PLAN.md) are in
  production since 24 Dec (`ed93c6c`). Imports
  use the text model (`AZURE_OPENAI_*`), which has to be able to read pictures; nobody has
  confirmed yet that it works in production. The archive tables keep their `ibo_` names.
- Issue 45 (choose the image model) is in production since 24 Dec (`ff959b3`). More models
  are added with `AZURE_IMAGE_2_*`, see [ENVIRONMENTS.md](ENVIRONMENTS.md).
- Issue 47 (a drawing to guide the image model) is in production since 24 Dec. The pad is
  `static/js/sketch.js`. The drawing goes to the model as a second image, which every GPT
  image model takes; what it means is explained in `figure_edit.build_sketch_prompt`. If
  marks are left in the results, try the API's `markup` field: it is made for drawings
  over a picture, but documented for GPT Image 2.5 only and not checked on Azure.
- The header measures itself (script in `base.html`): normal, `is-tight`, or `is-compact`
  with the menu button. In production since 24 Dec (`47da100`).
- Exam measurement (M1-M8 in [AGENTS.md](../AGENTS.md)) was rebuilt, in production since 24 Dec:
  event stream in `services/telemetry.py`, player in `static/js/exam.js`. The same change
  fixed answers lost when given quickly one after another, and the Next button.
- Addresses and devices no longer refuse anyone (issue 61), in production since 25 Dec. In
  production check Administration, Networks: it shows whether the site sees real addresses
  or Railway's own (then set `NBO_TRUSTED_PROXY_HOPS`).
- Questions are closed for practice until a reviewer opens them (`services/practice_pool.py`),
  in production since 24 Dec. **Practice stays empty until reviewers open questions** in the
  question bank.
- Measures of each sitting (issue 82) and a timeline page for any student (part of 83) are in
  production since 25 Dec: Administration, an exam, "Students".
- The load test (issue 60) and the repair of the freeze it found (`app/gate.py`) are in production
  since 25 Dec.
- Background marking (issue 62) is in production since 25 Dec.
- Closing exams in the background and stored figures (issue 63) are in production since 25 Dec.
- The exam paper prepared once (issue 64) is in production since 26 Dec, with a repair of signing
  in: a class that signed in at the same moment from a new address got error pages. A first
  version let students download a locked paper while they waited; the owner did not want that,
  and it was removed before it reached production.
- One small request for saving (issue 65) is in production since 26 Dec.
- On `dev` since 29 Dec, built together:
  - Issue 79: a student's figures are added up from the sittings that count. Before, marks of an
    exam showed in the statistics **before its results were published**.
  - Issue 80: other people see only the username. Results by topic stay public (owner, 29 Dec).
  - Issue 76, the checking half: a paper that is not complete cannot be published; preview.
  - Issue 67, the code: several copies of the site ([SCALING.md](SCALING.md)). Not tried on Railway.
  - All tests also run on Postgres, here and on GitHub.
- **Found, not fixed:** numeric and short-text questions have no field for their right answer in the
  editor, so they cannot be approved or used in an exam.
- Bulk registration (issue 73) waits for the owner's example of the government's CSV file.
- On `dev` since 29 Dec: the rush at the start and end (issue 68): a waiting page, starts spread
  over a minute with equal time, and closing sittings nobody handed in.
- In production since 29 Dec: the control panel for the day of an exam (issue 70). Alerts to phones
  need a Telegram bot ([EXAM_DAY.md](EXAM_DAY.md)); sending has never been tried for real.
- In production since 26 Dec: answers kept on the device without a connection (issue 69), questions
  reserved for an exam (issue 75), a fair comparison of answers (issue 84), and a repair of the
  numbers under Administration, Networks, which counted repeated sign-ins as other people.
- **Issue 84 is not marked as done:** of copies of 30 whole questions among 20,000 students it finds
  63 to 78% in true/false papers, less in other papers ([report](loadtest/2026-12-26-similarity.md)).
  The owner decides whether that is enough.
- Issue 75 is in production: an admin should look through the exams for old drafts: their
  questions are reserved now, and closed for practice.
- 762 tests pass, 2 are skipped. One migration head: `d3a79b4c5e6f`.

**Working on the next issues**

1. `git switch dev` and `git pull`.
2. Read the open issues in the production Issues panel, through the API once production
   has it and the owner has saved a token for the session. Reading the production
   database itself needs the owner's approval each time.
3. Fix on `dev`, with tests (`uv run pytest`).
4. Add a migration that marks the fixed issues Done, matched by number and the start
   of the wording (see `d2e3f4a5b6c7_review_locales_school_name.py`). A request made
   outside the panel is added to it by a migration.
5. Push to `dev`, check that the tests and the dev site pass, and let the owner try it.
6. Only when the owner says "promote": pull request from `dev` to `master`, merge,
   check production, then fast-forward `dev` to `master`.

**To confirm in production**

- Translation and imports with the real text model (`AZURE_OPENAI_*`).
- The second image model: it needs `AZURE_IMAGE_2_*` in the production environment too.

**Known follow-ups, not yet in the Issues panel**

- Review error and warning messages are in English only.
- A local SQLite database made before 30 Nov lacks the new columns. Run migrations
  on it or start a fresh one.

## Where things stand

- **Production:** https://nbo-platform-production.up.railway.app, deploys from `master`
  (commit `f06c1ce` when this was written).
- **Dev:** https://nbo-platform-dev.up.railway.app, deploys from `dev`, has its own
  database and an orange DEV banner. `dev` and `master` were identical when this was written.
- **Railway:** project `fulfilling-cat`, environments `production` and `dev`, services
  `nbo-platform` and `Postgres`. Deploys start from GitHub pushes; there is no manual step.
- **Issues:** all 35 issues in the Issues panel are Done.
- **Tests:** 183 pass (`uv run pytest`). GitHub runs them on every push to `dev` and `master`.
- **Database migrations:** one head, `a9b0c1d2e3f4`. Check with `alembic heads` before releasing.

## Working agreement

- New work is pushed to `dev` and checked on the dev site first.
- `master` only receives merges from `dev`, and only when the owner says "promote".
  The one exception so far was a small, approved hotfix (the archive export), merged back
  into `dev` straight afterwards.
- Every bug fix, change or feature is recorded as an issue in the Issues panel and marked
  Done when it ships (a data migration does this, matched by issue number and wording).
- Production deploys, reads of the production database, and edits to the assistant's own
  permission settings need explicit approval. Work on dev does not.

## What was built, in order

1. **Production recovery.** Fixed the 23 Oct outage (the Railway start command was missing
   from the stored deployment), moved the database from SQLite to Postgres, made the
   admin account persistent, and stopped Alembic switching off the app's logs.
2. **Image storage.** Uploaded figures are stored in the database so they survive deploys.
3. **Issues panel.** Staff report bugs, changes and features with a number, description,
   reporter, type and status. Issues can be edited after submitting, take attachments
   (images, PDF, text, Word, Excel; 5 files of 8 MB), and accept screenshots pasted from
   the clipboard. The history of this work is recorded there.
4. **Accounts and time.** Users have a first name and surname; sign-in accepts a username
   or an email (not case sensitive). Times are stored in UTC and shown in each viewer's own
   time zone. The owner account is `dayan.melisov@gmail.com`, username `admin`.
5. **Branding and phones.** The НБО logo is in the header and used as the site icon. The top
   menu collapses on phones, the creative page no longer overflows, the exam-submit dialog
   no longer stays open, the site header stays pinned while scrolling, and pages have
   side margins on phones.
6. **Question editor.** Review and Save sit at the bottom; figures come before statements;
   caption fields follow the language; the preview draws figures; Enter saves instead of
   adding a statement; one sticky language switch controls text, figures, statements and
   a per-language preview, and is remembered across saves.
7. **Environments.** A separate dev environment, automatic tests on GitHub, a health check
   that tests the database (`/healthz` returns 503 if it cannot), and automatic deploys
   from `master` and `dev`.
8. **IBO archive.**
   - Copied from production into dev through an admin-only export
     (`/admin/archive/export`) and an import (`/admin/archive/import`) that refuses to run on
     production.
   - Filed under eight common sections (Cell Biology, Genetics, Evolution, Animal and Plant
     Anatomy and Physiology, Ecology, Ethology, Biosystematics): 579 questions, about 220
     by printed name and 361 by reading each question
     (`app/archive/section_groups.json`).
   - Papers numbered 1 and 2 merged into A and B.
   - Filters apply as soon as they change.

## Open items and things to remember

- **Admin password.** The production admin still has the original demo password, and there
  is no change-password screen yet. This is the most important thing to fix next.
- **Section review.** The content-based section choices are judgement calls (for example
  the Genetics versus Evolution split, and immunology questions filed under Animal). They
  need a look; corrections go in `section_groups.json`.
- **Topics decision.** The question topics are still 7 combined ones (Genetics and Evolution
  together). Whether they should split into the archive's 8 sections has not been decided.
- **Figure upload** reloads the page, so unsaved text in the editor is lost.
- **Manual GitHub setting.** Protect `master` (Settings, Branches) so a pull request and
  passing tests are required.
- **Manual Railway setting.** Turn on alerts for the Postgres services. The health check
  only runs when a deployment starts, so it does not notice a database that fails later.
- **Dev leftovers.** Dev contains test data: question #1 and an issue called "[test] checking
  that pasted screenshots attach on dev".
- **Archive sources.** The archive's source PDFs are not in the repository. A new environment
  gets the archive only by importing an export from production (see ARCHIVE_SECTIONS.md and
  ENVIRONMENTS.md).
- **Access.** The dev admin login was given in the chat that produced this file; it is not
  repeated here. The Railway API token is an environment variable of the assistant's session
  and is not stored in the repository.
