# Importing question banks (issues 46 and 48)

Agreed with the owner on 23 Dec 2026. Each stage ships on its own.

1. **Archive for any olympiad.** Built 23 Dec: `ibo_olympiads`, the Olympiad filter,
   labels with the real source, `statements.needs_answer`.
2. **First imports:** PDF, CSV, Excel and JSON, with the whole flow below.
3. **Remaining formats:** Word, images and scans, Canvas exports.
4. **Finishing:** duplicates across banks, bulk approval, better figure cropping.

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
- The owner will send sample files. Stage 2 needs them.
