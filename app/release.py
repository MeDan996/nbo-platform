"""Everything that has to happen to the database once for each new version of the site.

    python -m app.release

By default every copy of the site does this when it starts, as it always has. Copies that start
together take turns, and those after the first find nothing left to do. With several copies it is
better done as a step of its own before any of them starts (Railway calls that the pre-deploy
command), with NBO_MIGRATE_ON_START=false on the copies. See docs/SCALING.md.

The old version of the site still runs while and after this happens. A migration must therefore not
take away or rename anything the old version uses; that is for the version after.
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine, pool, text

from app.config import settings
from app.db import Base, SessionLocal, _is_sqlite, engine, postgres_args

log = logging.getLogger("nbo")

ROOT = Path(__file__).resolve().parent.parent
LOCK = "SELECT pg_advisory_xact_lock(67, 1)"


class NotReady(RuntimeError):
    """The database is older than this version of the site."""


# --------------------------------------------------------------------------- #
# The tables
# --------------------------------------------------------------------------- #
def _alembic():
    from alembic.config import Config

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", settings.database_url.replace("%", "%%"))
    return cfg


def _run_migrations() -> None:
    """Apply pending Alembic migrations (idempotent)."""
    from alembic import command

    command.upgrade(_alembic(), "head")


@contextmanager
def _one_at_a_time():
    """Of several processes that start together, one works and the others wait here.

    The lock belongs to a transaction of a connection that does nothing else, so it also works
    through PgBouncer, and is gone when the process dies.
    """
    if _is_sqlite:
        yield
        return
    own = create_engine(settings.database_url, poolclass=pool.NullPool, connect_args=postgres_args())
    with own.begin() as connection:
        connection.execute(text(LOCK))
        yield


def check_tables() -> None:
    """Refuse to start before the release step was done.

    A database that is *newer* than this version is accepted: during a release a copy of the old
    version can be started again, and after a step back the old version runs for good.
    """
    from alembic.migration import MigrationContext
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(_alembic())
    with engine.connect() as connection:
        there = set(MigrationContext.configure(connection).get_current_heads())
    if there == set(script.get_heads()):
        return
    known = {revision.revision for revision in script.walk_revisions()}
    if there and not there <= known:
        log.warning("The database is newer than this version of the site (%s)", ", ".join(sorted(there)))
        return
    raise NotReady(
        "The database is older than this version of the site. Run `python -m app.release` first "
        "(the pre-deploy command), or remove NBO_MIGRATE_ON_START."
    )


# --------------------------------------------------------------------------- #
# What has to be in them
# --------------------------------------------------------------------------- #
def _bootstrap_admin() -> None:
    email, password = settings.bootstrap_admin_email, settings.bootstrap_admin_password
    if not (email and password):
        return
    from app.models.enums import Role
    from app.models.user import User
    from app.services.auth import hash_password

    with SessionLocal() as db:
        if db.query(User).filter(User.email == email).one_or_none() is not None:
            return
        db.add(
            User(
                email=email,
                username=(settings.bootstrap_admin_username or email.split("@")[0])[:50],
                first_name=settings.bootstrap_admin_first_name,
                last_name=settings.bootstrap_admin_last_name,
                full_name=f"{settings.bootstrap_admin_first_name} {settings.bootstrap_admin_last_name}".strip(),
                password_hash=hash_password(password),
                role=Role.ADMIN,
            )
        )
        db.commit()
        log.info("Bootstrapped admin %s", email)


def _seed_topics() -> None:
    from app.services.topics import ensure_topics

    with SessionLocal() as db:
        ensure_topics(db)
        db.commit()


def _seed_olympiads() -> None:
    from app.archive.olympiads import ensure_olympiads

    with SessionLocal() as db:
        ensure_olympiads(db)
        db.commit()


def _assign_section_groups() -> None:
    from app.archive.sections import assign_section_groups

    try:
        with SessionLocal() as db:
            changed = assign_section_groups(db)
            db.commit()
    except Exception:
        # Filing archive questions is a convenience; never stop the site starting.
        # (A local SQLite file created before the column existed is the usual cause.)
        log.exception("Could not assign archive section groups")
        return
    if changed:
        log.info("Assigned a section group to %d archive questions", changed)


def _stamp_resolved_issues() -> None:
    from app.services.issues import stamp_resolved

    try:
        with SessionLocal() as db:
            stamp_resolved(db)
            db.commit()
    except Exception:
        # A missing date is no reason to stop the site starting.
        log.exception("Could not date resolved issues")


# --------------------------------------------------------------------------- #
# All of it
# --------------------------------------------------------------------------- #
def prepare() -> None:
    """Safe to repeat, and safe when several processes do it at the same moment."""
    with _one_at_a_time():
        if _is_sqlite:
            # Local dev: create_all is a fast fallback when there is no migration step.
            Base.metadata.create_all(bind=engine)
        else:
            _run_migrations()
        _stamp_resolved_issues()
        _seed_topics()
        _seed_olympiads()
        _assign_section_groups()
        _bootstrap_admin()


def check_connections() -> None:
    """Say so when the copies of the site can ask for more connections than the database has.

    Never stops the site: it would only fail when all copies are busy at once.
    """
    if _is_sqlite or settings.database_pooler:  # PgBouncer has limits of its own
        return
    try:
        with engine.connect() as connection:
            free = connection.scalar(text(
                "SELECT sum(CASE WHEN name = 'max_connections' THEN setting::int ELSE -setting::int END)"
                " FROM pg_settings WHERE name IN"
                " ('max_connections', 'superuser_reserved_connections', 'reserved_connections')"
            ))
    except Exception:
        log.exception("Could not ask the database for its limit of connections")
        return
    mine, others = settings.connections, 0
    if settings.role == "web":
        mine *= settings.copies
        others = settings.model_copy(update={"role": "worker"}).connections
    elif settings.role == "all":
        mine *= settings.copies
    if mine + others > free:
        log.warning(
            "The site can ask for %d database connections (%d for each of %d copies, %d for the background "
            "service), but the database allows %d. Lower NBO_REQUEST_SLOTS, use PgBouncer, or raise "
            "max_connections. See docs/SCALING.md.",
            mine + others, settings.connections, settings.copies, others, free)
    else:
        log.info("Database connections: at most %d of %d", mine + others, free)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    prepare()
    print("The database is ready for this version of the site.", flush=True)


if __name__ == "__main__":
    main()
