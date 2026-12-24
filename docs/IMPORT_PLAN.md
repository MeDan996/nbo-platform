# Importing question banks (issues 46 and 48)

Agreed with the owner on 23 Dec 2026. Each stage ships on its own.

1. **Archive for any olympiad.** Built 23 Dec: `ibo_olympiads`, the Olympiad filter,
   labels with the real source, `statements.needs_answer`.
2. **First imports:** PDF, CSV, Excel and JSON, with the whole flow below. Built 23 Dec
   at `/creative/imports`. The end of this page says what the real model has been tried on.
3. **Remaining formats:** Word, photos and scans, Canvas exports, and collections, where each
   question has a source of its own. Built 24 Dec.
4. **Finishing:** built 24 Dec. Bulk approval and rejection with ticks in the question
   list (an AI-suggested answer stays unofficial), and duplicates pointed out. (Redrawing a figure's frame by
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
- One import is one paper, or one collection. In a collection, questions that name no
  source go to an olympiad, year and paper chosen in the plan (for example "Textbooks").

## How it is built

`app/services/imports/`: `readers` (file to pages), `documents` (Word and Canvas),
`pictures` (where a figure's picture comes from), `extract` (what the model is asked),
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
- Word files are read from their XML, once, at the time of upload: automatic numbers are
  worked out, pictures are taken out and numbered, highlighted or red and green text is
  marked. They are cut into blocks, at questions where possible, each headed by what stood
  above it. EMF and WMF drawings and charts cannot be read, and text boxes drawn over a
  picture are not part of it: the reviewer is told, and can upload a picture instead.
- Photos and scans become one PDF, in the order of their file names.
- Answers listed after the questions in the same file are read as a key, from the page
  given in the plan (`answers_from`). They find their question by part and number, or by
  the source line.
- Names are compared without regard to case, signs or look-alike Cyrillic letters.
- A question whose source is in the archive already cannot be approved; it is linked.
- Duplicates (`similar.py`) are found by wording, in the archive and earlier in the same
  import, after extraction and again when a job is sent for review. This is a warning, not
  a ban. Translations are not found, nor are copies already inside the archive.
- When a paper's numbering starts again (USABO Part C), the archive number continues and
  the label keeps the part ("C 1").

## Sample files (from the owner, 23 Dec; not in the repository)

- Toronto 2026: 50 questions, separate key.
- USABO 2018 Semifinal: 120 choice questions with highlighted answers, then Part C with
  3 written questions, numbered from 1 again and without answers.
- "Cell theory" (Word): 1,196 numbered items in 31 lists, in English and Russian with
  Kyrgyz headings; about half name a source, such as "2005 – А – 056 (ЭАБО)". The answers
  follow in the same file, from block 116 of 118. ЭАБО is the IBO; ВОБ appears to be the
  All-Russian olympiad (not the British one). The rest are textbook questions.

## What the real model has been tried on

The owner imported Toronto 2026 and USABO 2018 on dev on 24 Dec and found both good. Not
tried yet: the Word file (about 220 requests to the model), a Canvas export, photos.
