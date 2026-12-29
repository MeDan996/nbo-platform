# Environments and release workflow

Two deployments of the same app, each with its own database:

| | **Production** | **Dev** |
| --- | --- | --- |
| Git branch | `master` | `dev` |
| URL | <https://nbo-platform-production.up.railway.app> | <https://nbo-platform-dev.up.railway.app> |
| Railway | project `fulfilling-cat`, environment `production` | same project, environment `dev` |
| Database | its own Postgres service | its own Postgres service (separate data and password) |
| Marker | none | orange **DEV** banner on every page, and `noindex` |
| Deploys when | a commit lands on `master` | a commit lands on `dev` |

Nothing is shared between them. Test accounts, questions and issues created in
dev never appear in production, and the other way round.

## How a change reaches production

```
feature branch  ──►  dev  ──(tests + manual check on the dev site)──►  master
                      │                                                  │
                 Railway dev                                      Railway production
```

1. **Work on a branch** (or commit straight to `dev` for small changes).
2. **Push to `dev`.** GitHub runs the tests, and Railway builds and deploys the
   dev environment. Database migrations run automatically on start-up.
3. **Check it on the dev site** on a phone and a desktop. Log in, try the
   change, and try the things next to it.
4. **Promote to production** only when it works: merge `dev` into `master`
   (a pull request is best, so there is a record). Railway deploys production.
5. If production misbehaves, revert the merge on `master`, or redeploy the
   previous deployment from the Railway dashboard. If the release had a database
   migration, the previous version does not start by default, because it does not
   know the newer database: set `NBO_MIGRATE_ON_START=false` first. Versions from
   before issue #67 do not know that setting and cannot be brought back that way.

Rules of thumb:

- `master` only ever receives merges from `dev`. Never push new work straight to it.
- Keep `dev` ahead of `master`, never behind. After a hotfix on `master`, merge
  `master` back into `dev` straight away.
- A pushed database migration cannot be un-run on production. Look at the
  migration on dev first, and check that there is only one migration head
  (`alembic heads`).

## Automatic tests

`.github/workflows/tests.yml` runs `pytest` on every push and pull request to
`dev` and `master`. A red check means do not promote.

## Health check

`/healthz` answers `ok` only when the database responds to a query; otherwise
it returns `503 database unavailable`. Railway calls it while a new deployment
starts, and keeps the previous deployment running if the new one fails it. It
is checked when a deployment starts, not continuously, so use Railway's
notifications to catch a database that stops later.

## Configuration per environment

Both environments use the same variables. These differ:

| Variable | Production | Dev |
| --- | --- | --- |
| `NBO_SECRET_KEY` | its own random value | a different random value |
| `NBO_ENV_LABEL` | not set | `dev` (shows the banner and sets `noindex`) |
| `NBO_DATABASE_URL` | `${{Postgres.DATABASE_URL}}` | `${{Postgres.DATABASE_URL}}` (resolves to the dev database) |

Several copies of the site for a large exam, and a service for background work:
[SCALING.md](SCALING.md).

### Image models

The picture editor offers every image model configured on the service:

| Variable | Meaning |
| --- | --- |
| `AZURE_IMAGE_DEPLOYMENT` | Name of the first (usual) deployment |
| `AZURE_IMAGE_ENDPOINT` | Its address. The one Azure shows, ending in `/images/generations`, works too |
| `AZURE_IMAGE_API_KEY` | Its key; without one the app signs in with Entra ID |
| `AZURE_IMAGE_NAME` | Optional name for the picker |
| `AZURE_IMAGE_2_DEPLOYMENT` | A second deployment, and so on up to `AZURE_IMAGE_9_...` |
| `AZURE_IMAGE_2_ENDPOINT`, `AZURE_IMAGE_2_API_KEY` | Only if it is on another Azure resource |
| `AZURE_IMAGE_2_NAME` | Optional name for the picker; needed if two deployments have the same name |

The first admin of an empty database can be created at start-up with
`NBO_BOOTSTRAP_ADMIN_EMAIL`, `NBO_BOOTSTRAP_ADMIN_PASSWORD` and optionally
`NBO_BOOTSTRAP_ADMIN_USERNAME`, `NBO_BOOTSTRAP_ADMIN_FIRST_NAME`,
`NBO_BOOTSTRAP_ADMIN_LAST_NAME`. Remove the password variable once the account
exists; it is only read when that email does not exist yet.

## Resetting the dev database

Dev data is disposable. To start clean, delete the dev `Postgres` service's
volume data (or the service) in the Railway dashboard under environment `dev`
and redeploy: migrations rebuild the schema and the bootstrap admin is created
again. Never do this in `production`.

## Copying the IBO archive between environments

The archive is parsed from source PDFs that are not in the repository, so a
fresh environment starts with an empty archive. Copy it from production:

1. Sign in as an admin on production and download
   `/admin/archive/export` (a gzip file with every archive table and the figure images).
2. Sign in as an admin on the target environment and upload that file to
   `/admin/archive/import`, for example
   `curl -b cookies -F file=@dump.jsonl.gz <url>/admin/archive/import`.

The import replaces the target's archive and keeps row ids, so links between
rows stay intact. It is **refused on production** (any environment without
`NBO_ENV_LABEL`), so it cannot overwrite the real archive. Questions authors
created from the archive are not part of the copy. The dev copy was made this
way on 15 Nov 2026 (11,794 rows, about 87 MB compressed, a few seconds to load).

How the archive is organised into sections is described in [ARCHIVE_SECTIONS.md](ARCHIVE_SECTIONS.md).

## One-time GitHub setting (recommended)

Protect `master` (Settings → Branches → Add rule) so that it needs a pull
request and passing tests. This makes the flow above enforced instead of
a habit.
