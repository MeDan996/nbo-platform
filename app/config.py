"""Application settings, loaded from environment or a local .env file."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
UPLOAD_DIR = DATA_DIR / "uploads"


def _normalize_database_url(url: str) -> str:
    """Rewrite dialect prefixes so SQLAlchemy gets the right driver.

    Railway (and Heroku) set ``DATABASE_URL`` with the ``postgres://`` scheme,
    which SQLAlchemy 2.x no longer accepts.  We also make sure the psycopg
    (v3) async driver name is present.
    """
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


@dataclass(frozen=True)
class ImageModel:
    name: str
    endpoint: str
    deployment: str
    api_key: str = ""


def _api_address(url: str) -> str:
    """The address of the API. Azure's page for a deployment shows a longer one,
    ending in /images/generations, so accept that too."""
    return re.sub(r"/images/(generations|edits)$", "", url.strip().split("?")[0].rstrip("/"))


def _more_image_models(endpoint: str, api_key: str) -> list[ImageModel]:
    """AZURE_IMAGE_2_DEPLOYMENT, with _NAME, _ENDPOINT and _API_KEY if they differ
    from the first model's. A key only goes to the address it was given for."""
    env = {**dotenv_values(BASE_DIR / ".env"), **os.environ}
    found = []
    for n in range(2, 10):
        def value(name: str) -> str:
            return (env.get(f"AZURE_IMAGE_{n}_{name}") or "").strip()

        address = _api_address(value("ENDPOINT")) or endpoint
        if value("DEPLOYMENT") and address:
            key = value("API_KEY") or (api_key if address == endpoint else "")
            found.append(ImageModel(value("NAME") or value("DEPLOYMENT"), address, value("DEPLOYMENT"), key))
    return found


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="NBO_", env_file=BASE_DIR / ".env", extra="ignore"
    )

    secret_key: str = "dev-only-insecure-secret-change-me"
    database_url: str = f"sqlite:///{(DATA_DIR / 'nbo.db').as_posix()}"
    debug: bool = True
    # Names a non-production deployment (for example "dev"). When set, every page
    # shows a banner saying so and asks search engines not to index it.
    env_label: str = ""
    # How many requests for question bank imports run at the same time. 0 turns
    # the background work off.
    import_workers: int = 3
    # Several copies of the site, see docs/SCALING.md.
    # What this process does: `all` pages and background work (one service does everything),
    # `web` only pages, `worker` only background work. With `web`, a `worker` has to run too.
    role: Literal["all", "web", "worker"] = "all"
    # How many copies show pages. Changes nothing; the site warns at the start if the database
    # does not allow so many connections.
    copies: int = Field(1, ge=1)
    # false: the tables are brought up to date by `python -m app.release`, not by each copy.
    migrate_on_start: bool = True
    # true: the address of the database is that of a PgBouncer in transaction mode.
    database_pooler: bool = False
    # Requests that are worked on at the same time by one process. Each may hold a database
    # connection, see `connections`.
    request_slots: int = Field(30, ge=1)
    # Marks finished exams in the background. 0 turns it off: then they are marked when
    # someone opens the result or an organiser closes the exam.
    marking_workers: int = 1
    # Closes exams and computes their figures in the background. 0 turns it off: then an exam
    # is closed while the organiser waits.
    closing_workers: int = 1
    # Computes the measures of finished exams in the background. 0 turns it off.
    metrics_workers: int = 1
    # Notes who is writing an exam and how the site answers, and raises alerts. 0 turns it off.
    presence_workers: int = 1
    # A Telegram bot that tells the organisers of trouble during an exam: the token of the bot,
    # and the chats it writes to, separated by commas. Off unless both are set.
    alert_telegram_token: str = ""
    alert_telegram_chats: str = ""
    # The Azure OpenAI deployment that features such as the editor's translate
    # button call. Unless all three are set, those features are switched off.
    azure_openai_api_key: str = Field("", validation_alias="AZURE_OPENAI_API_KEY")
    azure_openai_endpoint: str = Field("", validation_alias="AZURE_OPENAI_ENDPOINT")
    azure_openai_deployment: str = Field("", validation_alias="AZURE_OPENAI_DEPLOYMENT")
    # The image model behind the figure editor. Without a key the app signs in
    # with Microsoft Entra ID (AZURE_TENANT_ID, AZURE_CLIENT_ID and
    # AZURE_CLIENT_SECRET on a server).
    azure_image_endpoint: str = Field("", validation_alias="AZURE_IMAGE_ENDPOINT")
    azure_image_deployment: str = Field("", validation_alias="AZURE_IMAGE_DEPLOYMENT")
    azure_image_api_key: str = Field("", validation_alias="AZURE_IMAGE_API_KEY")
    # What the picker calls it, if not by its deployment name.
    azure_image_name: str = Field("", validation_alias="AZURE_IMAGE_NAME")
    # More image models to choose from, set as AZURE_IMAGE_2_DEPLOYMENT and so on up
    # to 9, see `_more_image_models`.
    more_image_models: list[ImageModel] = []

    @model_validator(mode="after")
    def _find_image_models(self):
        self.azure_image_endpoint = _api_address(self.azure_image_endpoint)
        self.more_image_models = _more_image_models(self.azure_image_endpoint, self.azure_image_api_key)
        return self

    @model_validator(mode="before")
    @classmethod
    def _pick_database_url(cls, values):
        """Fall back to the bare DATABASE_URL env var that Railway injects."""
        if "database_url" not in values and not os.environ.get("NBO_DATABASE_URL"):
            raw = os.environ.get("DATABASE_URL")
            if raw:
                values["database_url"] = raw
        return values

    @model_validator(mode="after")
    def _normalise_db_url(self):
        self.database_url = _normalize_database_url(self.database_url)
        return self

    # Optional first-admin bootstrap: when both are set, startup creates this
    # admin if no user with that email exists. Never overwrites an existing user.
    bootstrap_admin_email: str | None = None
    bootstrap_admin_password: str | None = None
    # Optional details for that first admin; sensible defaults apply when unset.
    bootstrap_admin_username: str | None = None
    bootstrap_admin_first_name: str = "Administrator"
    bootstrap_admin_last_name: str = ""

    # i18n
    default_locale: str = "ru"
    locales: tuple[str, ...] = ("ru", "ky", "en")

    # Sessions
    session_cookie: str = "nbo_session"
    session_max_age: int = 60 * 60 * 24  # seconds
    cookie_secure: bool = False  # set true behind HTTPS

    # Networking / anti-cheat
    trusted_proxy_hops: int = 0

    # Anti-cheat thresholds (all overridable per exam)
    ip_shared_account_threshold: int = 3  # new accounts per IP and day before a note is made
    min_seconds_per_question: float = 4.0  # faster than this looks automated

    @property
    def connections(self) -> int:
        """The most database connections one process opens: one for each request the gate lets
        in, and those of the threads in the background."""
        work = max(8, self.import_workers + 5)
        return {"all": self.request_slots + work, "web": self.request_slots + 2, "worker": work + 2}[self.role]

    @property
    def upload_dir(self) -> Path:
        return UPLOAD_DIR


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    return settings


settings = get_settings()
