# Load test

Imitates a whole round of the olympiad: students sign in, start within a few minutes, answer,
lose their connection, and submit. Afterwards it asks the server for every answer they gave.

**It never touches production.** The tool works only with a site that calls itself `loadtest`
(`NBO_ENV_LABEL=loadtest`); production has no label and dev is called `dev`. It fills only an
empty database.

## One command

Needs an empty Postgres database whose name contains `loadtest`. It starts a copy of the site
on your machine, fills it, runs the round, prints the report and stops the copy.

```bash
uv run python -m loadtest --students 20000 --database postgresql://user:password@localhost/nbo_loadtest
```

Use a new database for each run.

| Option | Default | Meaning |
| --- | --- | --- |
| `--students` | 20000 | Students whose load is imitated |
| `--speed` | 60 | How much faster than life. 20,000 students at 60 are 334 imitated ones working 60 times faster, and a 3-hour exam takes 3 minutes. `1` imitates every student in real time |
| `--exam-minutes`, `--questions` | 180, 50 | The exam |
| `--sign-in-minutes`, `--rush-minutes` | 30, 5 | How long signing in and pressing Start are spread over |
| `--offline` | 0.1 | Share of students who lose their connection once for 1 to 5 minutes |
| `--finished` | 0 | Sittings that are over before the test, for work that grows with their number |
| `--workers` | 1 | Processes of the copy of the site |
| `--copies` | 1 | Copies of the site behind a small balancer, with a background service of their own, as in [SCALING.md](SCALING.md) |
| `--stop-copies` | | In the middle, tell one copy to stop and kill another. Both start again after 10 s. Needs 3 copies |
| `--processes` | 2 | Processes that imitate students |
| `--save` | | Write the report to a file, and the numbers to a `.json` beside it |

## A separate site on a server

The figures of one machine do not show what several servers can do. For that, make a third
Railway environment with its own Postgres and `NBO_ENV_LABEL=loadtest`, fill it, and run the
test from another machine:

```bash
NBO_ENV_LABEL=loadtest NBO_DATABASE_URL=<its database> uv run python -m loadtest --seed-only --students 20000
```

```bash
uv run python -m loadtest --students 20000 --url https://<its address>
```

Give the same `--students` and `--speed` to both. Servers cost money while they run, and a host may take a
heavy test for an attack: tell them beforehand.

## Reading the report

- **Passed** means: everyone submitted, no answer was lost, no request failed, and 95% of
  answers were safe within 1 second of the student giving them.
- With `--stop-copies`, connections that broke are listed but do not count. Errors that the site
  answered with, and lost answers, do.
- At a high `--speed` waiting answers join into one request more often than in life, so an
  overloaded site looks better than it is. See [saving](loadtest/2026-12-26-saving.md).
- "From an answer to it being safe" is what matters to a student. It includes waiting behind
  the previous save and all retries.
- If the report says that the tester itself was overloaded, the waiting times are too bad.

## Comparing two versions

Run the old and the new code in turn on the same machine, twice. A shared machine can be twice
as slow on another day, so a comparison with an older report proves nothing.

## Several copies

```bash
NBO_REQUEST_SLOTS=8 uv run python -m loadtest --copies 4 --stop-copies --students 1000 --speed 10 --exam-minutes 15 --sign-in-minutes 3 --rush-minutes 2 --database postgresql://user:password@localhost/nbo_loadtest
```

Copies x (`NBO_REQUEST_SLOTS` + 2) + 10 has to stay below the limit of Postgres. The ports after `--port`
are used too, one for each copy and one for the background service. [First results](loadtest/2026-12-29-copies.md).

## What it does not show

- Compressing time keeps the number of requests a second, but not the number of rows or open
  connections: 334 sittings, not 20,000. Use `--finished` for the first. Before round 1, run
  it once with `--speed 1`.
- Clicks of one student come faster than in life, so several can be joined into one save when
  the site is slow. A site that fails the test would do a little worse in life, not better.
- Pictures are not loaded, and all students share a fast network.
