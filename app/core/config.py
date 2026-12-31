import os
import re
from email.utils import getaddresses
from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, PostgresDsn, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# A plain DNS name with at least one dot: nothing that could break out of a CSP source list.
_HOST_RE = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")
_PATH_RE = re.compile(r"^(/[A-Za-z0-9._~-]+)*/?$")
R2_VARS = ("R2_ENDPOINT", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET", "R2_PUBLIC_URL")
# What a development SITE_URL may point at; anything else over https is a real deployment (a1 I3).
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}  # noqa: S104
# One mailbox, e.g. `UstoiMan <no-reply@ustoiman.tj>` or `no-reply@ustoiman.tj`.
_ADDR_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
_SMTP_HOST_RE = re.compile(r"^[A-Za-z0-9.:-]+$")
# The processes of one deployment; each checks what it itself needs at startup.
Service = Literal["web", "worker", "bot"]


def mailbox_address(value: str) -> str | None:
    """The address of one mailbox written as `addr` or `Name <addr>`, else None.

    Refuses line breaks (header injection), lists and anything that is not a plain address.
    """
    if any(ch in value for ch in "\r\n\0") or "," in value or ";" in value:
        return None
    parsed = getaddresses([value], strict=True)
    if len(parsed) != 1:
        return None
    address = parsed[0][1]
    return address if _ADDR_RE.fullmatch(address) else None


def _clean_https(value: str, name: str, *, allow_path: bool) -> str:
    """Rebuild an https URL from its checked parts; never echo the value in an error."""
    parts = urlsplit(value)
    host = (parts.hostname or "").lower()
    try:
        port = parts.port
    except ValueError:
        raise ValueError(f"{name} has an invalid port") from None
    if parts.scheme != "https" or not _HOST_RE.fullmatch(host):
        raise ValueError(f"{name} must be an https:// URL with a plain host name")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError(f"{name} must be a plain https:// URL without credentials or query")
    path = parts.path
    if not _PATH_RE.fullmatch(path) or (path.strip("/") and not allow_path):
        raise ValueError(f"{name} has an invalid path")
    return f"https://{host}" + (f":{port}" if port is not None else "") + path.rstrip("/")


def _host_matches(pattern: str, host: str) -> bool:
    """TrustedHostMiddleware's rule: an exact name, or `*.example.com` for its subdomains."""
    pattern = pattern.lower()
    if pattern.startswith("*."):
        return host.endswith(pattern[1:])
    return pattern == host


class Settings(BaseSettings):
    """Application settings, read from environment variables (and `.env` in development)."""

    # hide_input_in_errors: a failed setting is reported by name only, so a startup error can
    # never print a secret (SECRET_KEY, R2 keys) or a URL with credentials in it.
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True
    )

    app_env: Literal["development", "test", "staging", "production"] = "development"
    app_name: str = "UstoiMan"  # working brand name, exactly this casing (R-023)
    secret_key: SecretStr = Field(min_length=32)
    # Keys the HMAC of the admin sign-in code (week 10). The same value on the site (which checks
    # the code) and the bot service (whose worker makes it); unset: admin sign-in is refused.
    admin_code_secret: SecretStr | None = Field(default=None, min_length=32)
    # The secret part of the admin sign-in address, /admin/enter/<key> (R-033). Site only. Set:
    # the sign-in pages are 404 in a browser that has not opened that address. A new value
    # closes them for everyone until they open the new address. Unset (staging): always open.
    admin_entry_key: SecretStr | None = Field(default=None, min_length=32)
    # Keys the HMACs of the re-import blocklist (R-015, R-029). Site only; never rotate it: the
    # stored hashes would stop matching and removed people could be imported again. Unset: the
    # CSV import and approving a removal refuse (fail closed).
    blocklist_secret: SecretStr | None = Field(default=None, min_length=32)
    database_url: PostgresDsn
    allowed_hosts: list[str] = ["localhost", "127.0.0.1", "testserver"]
    log_level: str = "INFO"
    # Header a trusted proxy fills with the visitor's address, e.g. CF-Connecting-IP on Render
    # (Cloudflare in front). Unset: the connection address is used. Set it only when every
    # request passes through that proxy, or visitors could forge it (R-019).
    client_ip_header: str | None = None
    # Production refuses CLIENT_IP_HEADER unless this is set too (audit a1 M3): the VPS has no
    # proxy that overwrites such a header, so a copied staging value would let visitors pick
    # their own address and skip every per-IP limit.
    trust_client_ip_header: bool = False
    # Google sign-in (BRIEF §4.1). Both must be set to show the Google button.
    google_client_id: str | None = None
    google_client_secret: SecretStr | None = None
    # Telegram bot: sign-in, linking and phone sharing. The username alone shows the Telegram
    # buttons on the site; the token, webhook secret and URL are used only by the bot process.
    telegram_bot_token: SecretStr | None = None
    telegram_bot_username: str | None = None
    telegram_webhook_secret: SecretStr | None = None
    telegram_webhook_url: str | None = None
    # Background jobs (spec D7). RUN_WORKER=1 runs the worker loop in a thread of the bot
    # process (staging; Render free has no background workers). WORKER_WAKE_URL: the site GETs
    # it after a commit that queued a job, so the worker polls at once and a sleeping bot
    # service wakes up. No secrets in it; empty = no ping (production runs its own worker).
    run_worker: bool = False
    worker_wake_url: str | None = None
    # Public address of the site, no trailing slash; the bot builds absolute links from it.
    site_url: str = "http://localhost:8000"
    # Uploaded images (avatars, portfolio) are stored here when R2 is not configured.
    media_root: str = "media"
    # Cloudflare R2 (spec 2026-11-23 §D8). All five set: images go to the bucket and are served
    # from R2_PUBLIC_URL (no trailing slash); otherwise local disk (never in production, where
    # storage fails closed). The site and the worker (it deletes photo files) need them.
    r2_endpoint: str | None = None
    r2_access_key_id: SecretStr | None = None
    r2_secret_access_key: SecretStr | None = None
    r2_bucket: str | None = None
    r2_public_url: str | None = None
    # None means "decide by APP_ENV": on in development and test, off on staging and production
    # (Render's disk is ephemeral) unless set explicitly. Off hides upload controls, POSTs are 404.
    uploads_enabled: bool | None = None
    # Sentry error monitoring (PRODUCT_RULES A3, R-024): on only when SENTRY_DSN is set.
    # The release defaults to RENDER_GIT_COMMIT, then APP_COMMIT, when SENTRY_RELEASE is not set.
    sentry_dsn: SecretStr | None = None
    sentry_release: str | None = None
    # Outgoing email (PRODUCT_RULES A4, audit a1 C1). SMTP_HOST set: email goes out through this
    # relay in every environment. Unset: development and staging write it to the log, and in
    # production the site and the worker refuse to start. No provider defaults here: the port
    # follows SMTP_SECURITY (587 STARTTLS, 465 SSL); provider values live in .env.prod.example.
    smtp_host: str | None = None
    smtp_port: int | None = None
    smtp_user: str | None = None
    smtp_password: SecretStr | None = None
    smtp_security: Literal["starttls", "ssl"] = "starttls"
    email_from: str | None = None
    # Replies to our emails go here (e.g. the support address); unset: no Reply-To header.
    email_reply_to: str | None = None
    plan_limits: dict[str, dict[str, int]] = {
        "free": {
            "collections": 30,
            "photos_per_collection": 60,
            "specialties": 10,
            "primary_specialties": 3,
            "areas": 20,
            "services": 20,
        }
    }

    @field_validator("database_url", mode="before")
    @classmethod
    def _use_psycopg_driver(cls, value: str) -> str:
        # Hosts hand out postgres:// or postgresql:// URLs;
        # SQLAlchemy needs the psycopg 3 driver name.
        if isinstance(value, str):
            for prefix in ("postgres://", "postgresql://"):
                if value.startswith(prefix):
                    return "postgresql+psycopg://" + value[len(prefix) :]
        return value

    @field_validator(
        "r2_endpoint",
        "r2_access_key_id",
        "r2_secret_access_key",
        "r2_bucket",
        "r2_public_url",
        "sentry_dsn",
        "sentry_release",
        "worker_wake_url",
        "admin_code_secret",
        "admin_entry_key",
        "blocklist_secret",
        "smtp_host",
        "smtp_port",
        "smtp_user",
        "smtp_password",
        "email_from",
        "email_reply_to",
        mode="before",
    )
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        if isinstance(value, SecretStr):
            value = value.get_secret_value()
        if isinstance(value, str):
            return value.strip() or None
        return value

    @field_validator("r2_endpoint", "r2_public_url")
    @classmethod
    def _https_url(cls, value: str | None, info) -> str | None:  # type: ignore[no-untyped-def]
        if value is None:
            return None
        name = info.field_name.upper()
        # The endpoint is the account's S3 address: a host only. The public URL may have a path.
        return _clean_https(value, name, allow_path=name == "R2_PUBLIC_URL")

    @field_validator("smtp_security", mode="before")
    @classmethod
    def _blank_is_starttls(cls, value: object) -> object:
        return "starttls" if isinstance(value, str) and not value.strip() else value

    @field_validator("smtp_host")
    @classmethod
    def _smtp_host(cls, value: str | None) -> str | None:
        if value is not None and not _SMTP_HOST_RE.fullmatch(value):
            raise ValueError("SMTP_HOST must be a plain host name or address")
        return value

    @field_validator("email_from", "email_reply_to")
    @classmethod
    def _one_mailbox(cls, value: str | None, info) -> str | None:  # type: ignore[no-untyped-def]
        if value is not None and mailbox_address(value) is None:
            name = info.field_name.upper()
            raise ValueError(f"{name} must be one address, like: UstoiMan <no-reply@example.com>")
        return value

    @field_validator("run_worker", "trust_client_ip_header", mode="before")
    @classmethod
    def _blank_is_off(cls, value: object) -> object:
        return False if isinstance(value, str) and not value.strip() else value

    @field_validator("worker_wake_url")
    @classmethod
    def _wake_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parts = urlsplit(value)
        # http is fine locally; never credentials or a query, so the ping carries nothing.
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("WORKER_WAKE_URL must be an http(s):// URL")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise ValueError("WORKER_WAKE_URL must not contain credentials or a query")
        return value

    @model_validator(mode="after")
    def _add_platform_host(self) -> "Settings":
        # Render sets RENDER_EXTERNAL_HOSTNAME for each service; trust it automatically.
        host = os.environ.get("RENDER_EXTERNAL_HOSTNAME")
        if host and host not in self.allowed_hosts:
            self.allowed_hosts = [*self.allowed_hosts, host]
        if self.sentry_release is None:
            # Render's commit on staging; the VPS image carries its own (Dockerfile APP_COMMIT).
            commit = os.environ.get("RENDER_GIT_COMMIT") or os.environ.get("APP_COMMIT") or ""
            self.sentry_release = commit.strip() or None
        if self.uploads_enabled is None:
            self.uploads_enabled = not self.is_production_like
        # Uploads on staging/production without R2 would land on Render's wiped disk: refuse.
        missing = self.r2_missing
        if self.is_production_like and self.uploads_enabled and missing:
            raise ValueError(
                "UPLOADS_ENABLED is true on staging/production but R2 is not fully configured; "
                "missing: " + ", ".join(missing)
            )
        if self.smtp_host is not None and self.email_from is None:
            raise ValueError("EMAIL_FROM must be set when SMTP_HOST is set")
        site = urlsplit(self.site_url)
        site_host = (site.hostname or "").lower()
        # a1 I3: APP_ENV defaults to development, which fails open (no __Host- cookies, no HSTS,
        # /docs public, links printed to the log). A real https address never runs as that.
        if (
            self.app_env == "development"
            and site.scheme == "https"
            and site_host not in _LOCAL_HOSTS
        ):
            raise ValueError(
                "SITE_URL is a public https:// address but APP_ENV is development (or not set): "
                "set APP_ENV=production (or staging)"
            )
        if self.app_env == "production":
            if site.scheme != "https" or site_host in _LOCAL_HOSTS:
                raise ValueError("SITE_URL must be a public https:// URL in production")
            key = self.secret_key.get_secret_value()
            if len(key.encode()) < 32 or "change-me" in key:
                raise ValueError("SECRET_KEY must be a random value of at least 32 bytes")
            # a1 M2: TrustedHostMiddleware is the last line against Host-header tricks.
            if "*" in self.allowed_hosts or not any(
                _host_matches(pattern, site_host) for pattern in self.allowed_hosts
            ):
                raise ValueError(
                    "ALLOWED_HOSTS must list the SITE_URL host in production, without '*'"
                )
            if (self.client_ip_header or "").strip() and not self.trust_client_ip_header:
                raise ValueError(
                    "CLIENT_IP_HEADER is set in production: leave it empty behind Caddy, or set "
                    "TRUST_CLIENT_IP_HEADER=1 only if a proxy in front overwrites that header"
                )
        return self

    def startup_problem(self, service: Service) -> str | None:
        """Why this production service must not start, naming the variables (never values).

        Per service, because each gets only what it needs (R-021, compose.prod.yml): the site and
        the worker send email, make or check admin codes and delete photo files from R2; only the
        site keys the blocklist and hides the admin sign-in. The bot does none of it, unless it
        runs the worker too (RUN_WORKER, staging style).
        """
        if self.app_env != "production":
            return None
        works = service in ("web", "worker") or (service == "bot" and self.run_worker)
        missing: list[str] = []
        if works:
            smtp = {
                "SMTP_HOST": self.smtp_host,
                "SMTP_USER": self.smtp_user,
                "SMTP_PASSWORD": self.smtp_password,
                "EMAIL_FROM": self.email_from,
            }
            missing += [name for name, value in smtp.items() if value is None]
            if self.admin_code_secret is None:
                missing.append("ADMIN_CODE_SECRET")
            # Review C1: without R2 a delete would hit a local disk and leave the files in R2.
            missing += self.r2_missing
        if service == "web" and self.blocklist_secret is None:
            missing.append("BLOCKLIST_SECRET")
        if service == "web" and self.admin_entry_key is None:
            missing.append("ADMIN_ENTRY_KEY")
        if not missing:
            return None
        return f"APP_ENV=production: the {service} service cannot start without " + ", ".join(
            missing
        )

    @property
    def smtp_port_or_default(self) -> int:
        if self.smtp_port is not None:
            return self.smtp_port
        return 465 if self.smtp_security == "ssl" else 587

    def limit(self, name: str, plan: str = "free") -> int:
        return self.plan_limits[plan][name]

    @property
    def is_production_like(self) -> bool:
        return self.app_env in {"staging", "production"}

    @property
    def google_enabled(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret)

    @property
    def telegram_enabled(self) -> bool:
        # The site only links to the bot, so the username is enough; the token lives only on
        # the bot service (least privilege, R-021 D8).
        return bool(self.telegram_bot_username)

    @property
    def r2_missing(self) -> list[str]:
        """Names (never values) of the R2 variables that are not set."""
        values = (
            self.r2_endpoint,
            self.r2_access_key_id,
            self.r2_secret_access_key,
            self.r2_bucket,
            self.r2_public_url,
        )
        return [name for name, value in zip(R2_VARS, values, strict=True) if value is None]

    @property
    def r2_enabled(self) -> bool:
        return not self.r2_missing

    @property
    def r2_public_origin(self) -> str | None:
        """`https://host[:port]` of the public bucket URL (for the CSP), or None when R2 is off.

        Built from the validated host and port, never from the raw netloc.
        """
        if not self.r2_enabled or self.r2_public_url is None:
            return None
        parts = urlsplit(self.r2_public_url)
        host = (parts.hostname or "").lower()
        return f"https://{host}" + (f":{parts.port}" if parts.port is not None else "")

    @property
    def secure_cookies(self) -> bool:
        # Staging and production are HTTPS, so cookies get the __Host- prefix and Secure.
        # Development and tests run on plain http://localhost, where the prefix would be
        # refused by some browsers; they use the same names without the prefix (dev-only).
        return self.is_production_like


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
