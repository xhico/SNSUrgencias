"""Environment-driven configuration, validated once at startup."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

VERSION = "1.0.0"

DEFAULT_USER_AGENT = f"SNSUrgencias/{VERSION} (+https://github.com/xhico/SNSUrgencias)"
DEFAULT_PAGE_URL = "https://www.sns.gov.pt/servicos-de-urgencia-sns/"
# Where the report's public dataset answers queries, and the report key the
# SNS page embedded when this was written. The key is re-read from the page
# on every run; these are only the fallback if the page cannot be read.
DEFAULT_PBI_API = "https://wabi-north-europe-api.analysis.windows.net"
DEFAULT_PBI_KEY = "ef7ddfd9-bcad-4942-9dbe-f6863c3ff573"

# Each check is three small requests to the SNS dataset. The dataset itself
# refreshes about every 40 minutes, so checking much more often than that
# finds nothing new and only adds load to a public service.
MIN_CHECK_MINUTES = 10

_TRUTHY = {"1", "true", "yes", "on"}
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


class ConfigError(Exception):
    """Raised when the environment is missing or malformed."""


def _raw(name: str, default: str | None = None) -> str | None:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return value.strip()


def _int(name: str, default: int) -> int:
    value = _raw(name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a whole number, got {value!r}") from exc


def _bool(name: str, default: bool) -> bool:
    value = _raw(name)
    return default if value is None else value.casefold() in _TRUTHY


def _csv(name: str, default: str = "") -> list[str]:
    return [part.strip() for part in (_raw(name, default) or "").split(",") if part.strip()]


def _float(name: str) -> float | None:
    value = _raw(name)
    if value is None:
        return None
    try:
        return float(value)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {value!r}") from exc


def _times(name: str, default: str) -> list[time]:
    out = []
    for part in _csv(name, default):
        match = _TIME_RE.match(part)
        if not match or int(match.group(1)) > 23 or int(match.group(2)) > 59:
            raise ConfigError(f"{name} must be HH:MM times separated by commas, got {part!r}")
        out.append(time(int(match.group(1)), int(match.group(2))))
    if not out:
        raise ConfigError(f"{name} needs at least one HH:MM time")
    return sorted(set(out))


@dataclass(frozen=True)
class SmtpConfig:
    host: str
    port: int
    username: str
    password: str
    use_starttls: bool
    use_ssl: bool
    sender: str
    recipients: list[str]
    timeout: int = 30


@dataclass(frozen=True)
class Config:
    briefing_times: list[time]
    check_minutes: int  # between briefings: check for changes this often; 0 disables
    check_nearest: int  # only changes at this many hospitals closest to home trigger an update; 0 = any
    timezone: ZoneInfo
    run_on_start: bool
    watch: list[str]
    regions: list[str]
    types: list[str]
    home: tuple[float, float] | None
    max_distance_km: float
    state_dir: str
    page_url: str
    pbi_api: str
    pbi_key: str
    user_agent: str
    http_timeout: int
    log_level: str
    smtp: SmtpConfig
    dry_run: bool

    @property
    def state_file(self) -> str:
        return os.path.join(self.state_dir, "state.json")

    @property
    def heartbeat_file(self) -> str:
        return os.path.join(self.state_dir, "heartbeat")


def load_env_file() -> None:
    """Copy .env (or stack.env) into the environment for local runs.

    In Docker the environment comes from the compose file. Real environment
    variables always win over anything read here.
    """
    for candidate in (".env", "stack.env"):
        if not os.path.exists(candidate):
            continue
        with open(candidate, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                    value = value[1:-1]
                os.environ.setdefault(key.strip(), value)
        return


def load(require_smtp: bool = True) -> Config:
    """Read the environment into a validated Config, or raise ConfigError."""
    load_env_file()

    tz_name = _raw("SNS_TIMEZONE", "Europe/Lisbon") or "Europe/Lisbon"
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(f"SNS_TIMEZONE {tz_name!r} is not a known time zone") from exc

    lat, lon = _float("HOME_CENTER_LAT"), _float("HOME_CENTER_LON")
    if (lat is None) != (lon is None):
        raise ConfigError("Set both HOME_CENTER_LAT and HOME_CENTER_LON, or neither")
    if lat is not None and lon is not None and not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ConfigError(f"HOME_CENTER_LAT/HOME_CENTER_LON out of range: ({lat}, {lon})")
    home = (lat, lon) if lat is not None and lon is not None else None

    max_distance = _float("SNS_MAX_DISTANCE_KM") or 0.0
    if max_distance < 0:
        raise ConfigError("SNS_MAX_DISTANCE_KM cannot be negative")
    if max_distance and not home:
        raise ConfigError("SNS_MAX_DISTANCE_KM needs HOME_CENTER_LAT and HOME_CENTER_LON")

    check_minutes = _int("SNS_CHECK_MINUTES", 60)
    if check_minutes and not MIN_CHECK_MINUTES <= check_minutes <= 1440:
        raise ConfigError(
            f"SNS_CHECK_MINUTES must be 0 (off) or between {MIN_CHECK_MINUTES} and 1440, got {check_minutes}"
        )
    check_nearest = _int("SNS_CHECK_NEAREST", 3)
    if check_nearest < 0:
        raise ConfigError("SNS_CHECK_NEAREST cannot be negative (0 means any hospital)")

    dry_run = _bool("SNS_DRY_RUN", False)
    recipients = _csv("EMAIL_TO")
    smtp_host = _raw("SMTP_HOST", "") or ""
    if require_smtp and not dry_run:
        if not recipients:
            raise ConfigError("EMAIL_TO is required (comma-separated list of recipients)")
        if not smtp_host:
            raise ConfigError("SMTP_HOST is required unless SNS_DRY_RUN=true")

    use_ssl = _bool("SMTP_SSL", False)
    smtp = SmtpConfig(
        host=smtp_host,
        port=_int("SMTP_PORT", 465 if use_ssl else 587),
        username=_raw("SMTP_USERNAME", "") or "",
        password=_raw("SMTP_PASSWORD", "") or "",
        use_starttls=_bool("SMTP_STARTTLS", not use_ssl),
        use_ssl=use_ssl,
        sender=_raw("EMAIL_FROM") or _raw("SMTP_USERNAME", "") or "",
        recipients=recipients,
        timeout=_int("SMTP_TIMEOUT", 30),
    )
    if require_smtp and not dry_run and not smtp.sender:
        raise ConfigError("EMAIL_FROM (or SMTP_USERNAME) is required to set the From address")

    return Config(
        briefing_times=_times("SNS_BRIEFING_TIMES", "08:00"),
        check_minutes=check_minutes,
        check_nearest=check_nearest,
        timezone=tz,
        run_on_start=_bool("SNS_RUN_ON_START", False),
        watch=_csv("SNS_WATCH"),
        regions=_csv("SNS_REGIONS"),
        types=_csv("SNS_TYPES"),
        home=home,
        max_distance_km=max_distance,
        state_dir=_raw("SNS_STATE_DIR", "/data") or "/data",
        page_url=_raw("SNS_PAGE_URL", DEFAULT_PAGE_URL) or DEFAULT_PAGE_URL,
        pbi_api=(_raw("SNS_PBI_API", DEFAULT_PBI_API) or DEFAULT_PBI_API).rstrip("/"),
        pbi_key=_raw("SNS_PBI_KEY", DEFAULT_PBI_KEY) or DEFAULT_PBI_KEY,
        user_agent=_raw("SNS_USER_AGENT", DEFAULT_USER_AGENT) or DEFAULT_USER_AGENT,
        http_timeout=_int("SNS_HTTP_TIMEOUT", 60),
        log_level=(_raw("LOG_LEVEL", "INFO") or "INFO").upper(),
        smtp=smtp,
        dry_run=dry_run,
    )


def _describe_checks(config: Config) -> str:
    if not config.check_minutes:
        return "desativada"
    if config.check_nearest and config.home:
        which = f"um dos {config.check_nearest} hospitais mais próximos"
    elif config.check_nearest:
        which = "qualquer hospital (sem casa definida, não há mais próximos)"
    else:
        which = "qualquer hospital"
    return f"a cada {config.check_minutes} min, reenvia se mudar {which}"


def describe(config: Config) -> list[str]:
    """Human-readable config summary for the startup log (no secrets)."""
    times = ", ".join(t.strftime("%H:%M") for t in config.briefing_times)
    return [
        f"Resumo às       : {times} ({config.timezone.key})",
        f"Verificação     : {_describe_checks(config)}",
        f"Arranque        : {'envia já' if config.run_on_start else 'só recupera um resumo de hoje em falta'}",
        f"Seguir          : {', '.join(config.watch) or '—'}",
        f"Regiões         : {', '.join(config.regions) or 'todas'}",
        f"Tipos           : {', '.join(config.types) or 'todos'}",
        # Whether a home is set, never where it is: logs travel further than mail.
        f"Casa            : {'definida, ordenado por distância' if config.home else 'não definida'}",
        f"Raio            : {f'{config.max_distance_km:g} km' if config.max_distance_km else 'sem limite'}",
        f"Estado          : {config.state_file}",
        f"SMTP            : {config.smtp.host or '—'}:{config.smtp.port} "
        f"({'SSL' if config.smtp.use_ssl else 'STARTTLS' if config.smtp.use_starttls else 'plain'})",
        f"De              : {config.smtp.sender or '—'}",
        f"Para            : {', '.join(config.smtp.recipients) or '—'}",
        f"Dry run         : {config.dry_run}",
    ]
