# Importing question banks (issues 46 and 48)

Agreed with the owner on 23 Dec 2026. Each stage ships on its own.

1. **Archive for any olympiad.** Built 23 Dec: `ibo_olympiads`, the Olympiad filter,
   labels with the real source, `statements.needs_answer`.
2. **First imports:** PDF, CSV, Excel and JSON, with the whole flow below. Built 23 Dec
   at `/creative/imports`. Not yet tried with the real model: see "Still to check".
3. **Remaining formats:** Word, images and scans, Canvas exports.
4. **Finishing:** duplicates across banks, bulk approval. (Redrawing a figure's frame by
   hand is already in stage 2.)

## The flow

Upload one or more files as a job, with any notes → the AI proposes a plan (what each
file is, its language, olympiad, year, paper, how many questions) → a person corrects
or confirms it → extraction in small batches, matching questions to answers and
explanations → automatic checks → review beside the source page → approved questions
join the archive and can be used as templates.

Progress is kept in the database, so a job continues after a deployment.

## Decisions

- Any reviewer or admin approves an import, except the person who uploaded it. Admins
  may approve their own.
- The AI may suggest a missing answer. It is marked as AI-suggested and is never
  official until a reviewer confirms it. `build_draft` already trusts only answers
  whose status is `official` or `corrected`; store suggestions as `suggested`.
- The owner says all the banks are from open sources and may be reused. Record the
  source and terms of each on the Olympiads page; originals stay visible to staff only.
- One import is one paper, in one or more files.

## How it is built

`app/services/imports/`: `readers` (file to pages), `extract` (what the model is asked),
`assemble` (replies to questions, and the checks), `publish` (into the archive) and
`worker` (the background work). Tables: `app/models/imports.py`.

- Every request to the model is a row in `import_tasks`, taken by threads in the web
  process under a lease. After a deployment the work goes on; a request that was cut
  short is made again when its lease runs out (9 minutes). `NBO_IMPORT_WORKERS` sets how
  many run at once (3; 0 turns them off).
- Pages go to the model as text and as pictures, four at a time plus one more for
  questions that run over. A reply that is too long, or refused, is asked again in halves.
- Highlighted words are found from the PDF itself and marked `[[ ]]` in the text, so a
  highlighted answer does not depend on the model's eyesight. Highlighting is removed
  from cut-out figures.
- When a paper's numbering starts again (USABO Part C), the archive number continues and
  the label keeps the part ("C 1").

## Sample files (from the owner, 23 Dec; not in the repository)

- Toronto 2026: 50 questions, separate key.
- USABO 2018 Semifinal: 120 choice questions with highlighted answers, then Part C with
  3 written questions, numbered from 1 again and without answers.
- "Cell theory" (Word, stage 3): about 16,000 paragraphs of textbook, IBO, BBO and other
  questions in English, Russian and Kyrgyz. It mixes many sources, so "one import is one
  paper" does not fit it; stage 3 needs a source for each question.

## Still to check

Import the two PDFs on dev with the real model. Expect 50 and 123 questions, Toronto's
answers equal to its key, and USABO's equal to the highlighted options.
