"""Fetch the SNS emergency-department rota.

https://www.sns.gov.pt/servicos-de-urgencia-sns/ is a WordPress page whose only
content is a "publish to web" Power BI report. The report is backed by a public
dataset that answers plain JSON queries, so rather than scrape a rendered page
this module talks to the same endpoints the embedded report does:

1. read the SNS page and pull the report's resource key out of the iframe URL,
   so a republished report is picked up without a config change;
2. GET modelsAndExploration for the dataset's model id;
3. POST one semantic query to querydata for every schedule slot, all hospitals,
   all seven days the report publishes (today plus six);
4. decode the compressed "DSR" result format into flat rows.

One run is three small requests. Standard library only.
"""

from __future__ import annotations

import base64
import gzip
import json
import logging
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

from config import Config

logger = logging.getLogger(f"snsurgencias.{__name__}")

ULS = "Tipologias de Urgência (ULS)"
SCHEDULE = "Horários"

# (alias, entity, property). HospEmTypeId identifies one service at one
# hospital, e.g. the paediatric ER at Hospital Santa Maria.
COLUMNS = [
    ("code", ULS, "HospEmTypeId"),
    ("region", ULS, "Region"),
    ("uls", ULS, "ULS"),
    ("hospital", ULS, "Instituição"),
    ("kind", SCHEDULE, "EmergencyType"),
    ("day", SCHEDULE, "DateSk"),
    ("hours", SCHEDULE, "Horário"),
    ("state", SCHEDULE, "Estado"),
    ("state_id", SCHEDULE, "Id Estado"),
    ("note", SCHEDULE, "Notas"),
    ("updated", SCHEDULE, "DataAtualizacao"),
]

# Seven days of every service is ~1,200 rows; the window leaves ample room.
ROW_WINDOW = 30000

# Only an iframe's src: the site's navigation menu links to other Power BI
# reports (heavy medical equipment, ...) that would otherwise match first.
_EMBED_RE = re.compile(r"<iframe[^>]*?\ssrc=[\"']\s*https://app\.powerbi\.com/view\?r=([A-Za-z0-9_\-=%]+)", re.I)
_HOURS_RE = re.compile(r"(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})")


class SnsError(Exception):
    """The rota could not be fetched or understood."""


@dataclass(frozen=True)
class Slot:
    """One line of the rota: a service, a day, a time range and its state."""

    code: str
    region: str
    uls: str
    hospital: str
    kind: str
    day: date
    start: int  # minutes after midnight
    end: int  # minutes after midnight, 1440 for 24:00
    state: str
    state_id: int
    note: str


@dataclass
class Snapshot:
    slots: list[Slot]
    fetched_at: datetime
    # When SPMS last refreshed the dataset, in Portuguese local time.
    updated_at: datetime | None = None
    days: list[date] = field(default_factory=list)


def _request(cfg: Config, url: str, *, body: dict | None = None, key: str | None = None) -> bytes:
    headers = {"User-Agent": cfg.user_agent, "Accept-Encoding": "gzip"}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if key:
        headers["X-PowerBI-ResourceKey"] = key

    request = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(request, timeout=cfg.http_timeout) as response:
            raw = response.read()
            if response.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            return raw
    except urllib.error.HTTPError as exc:
        raise SnsError(f"HTTP {exc.code} from {url.split('?')[0]}") from exc
    except (urllib.error.URLError, OSError, EOFError) as exc:
        raise SnsError(f"{type(exc).__name__} contacting {url.split('?')[0]}: {exc}") from exc


def _json(raw: bytes, what: str) -> dict:
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise SnsError(f"{what} did not return JSON") from exc


def discover_key(cfg: Config) -> str:
    """The report's resource key, read from the iframe on the SNS page.

    Falls back to the configured key when the page is unreachable or has
    changed shape: the report itself usually outlives a page redesign.
    """
    try:
        page = _request(cfg, cfg.page_url).decode("utf-8", "replace")
    except SnsError as exc:
        logger.warning("SNS page unavailable (%s) — using the configured report key", exc)
        return cfg.pbi_key

    match = _EMBED_RE.search(page)
    if not match:
        logger.warning("No Power BI report found on %s — using the configured report key", cfg.page_url)
        return cfg.pbi_key

    token = match.group(1).replace("%3D", "=")
    try:
        decoded = json.loads(base64.b64decode(token + "=" * (-len(token) % 4)))
        key = str(decoded["k"])
    except (ValueError, KeyError, TypeError):
        logger.warning("Could not decode the report token on %s — using the configured key", cfg.page_url)
        return cfg.pbi_key

    if key != cfg.pbi_key:
        logger.info("SNS page embeds report key %s (configured: %s)", key, cfg.pbi_key)
    return key


def _model(cfg: Config, key: str) -> tuple[int, str, str | None]:
    url = f"{cfg.pbi_api}/public/reports/{key}/modelsAndExploration?preferReadOnlySession=true"
    payload = _json(_request(cfg, url, key=key), "modelsAndExploration")
    try:
        model = payload["models"][0]
        report = (payload.get("exploration") or {}).get("report") or {}
        return int(model["id"]), str(model["dbName"]), report.get("objectId")
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise SnsError("modelsAndExploration has no model — has the report changed?") from exc


def _query_body(model_id: int, dataset: str, report: str | None) -> dict:
    aliases: dict[str, str] = {}
    sources = []
    for _, entity, _ in COLUMNS:
        if entity not in aliases:
            aliases[entity] = f"t{len(aliases)}"
            sources.append({"Name": aliases[entity], "Entity": entity, "Type": 0})

    select = [
        {"Column": {"Expression": {"SourceRef": {"Source": aliases[entity]}}, "Property": prop}, "Name": alias}
        for alias, entity, prop in COLUMNS
    ]
    context = {"DatasetId": dataset}
    if report:
        context["Sources"] = [{"ReportId": report}]

    return {
        "version": "1.0.0",
        "queries": [
            {
                "Query": {
                    "Commands": [
                        {
                            "SemanticQueryDataShapeCommand": {
                                "Query": {"Version": 2, "From": sources, "Select": select},
                                "Binding": {
                                    "Primary": {"Groupings": [{"Projections": list(range(len(select)))}]},
                                    "DataReduction": {"DataVolume": 4, "Primary": {"Window": {"Count": ROW_WINDOW}}},
                                    "Version": 1,
                                },
                            }
                        }
                    ]
                },
                "QueryId": "",
                "ApplicationContext": context,
            }
        ],
        "cancelQueries": [],
        "modelId": model_id,
    }


def decode_dsr(payload: dict) -> list[list]:
    """Flatten Power BI's DSR result into rows of plain values.

    DSR compresses aggressively: the first row carries a schema ("S"), each
    row lists only the values that changed ("C"), with bitmasks for values
    repeated from the previous row ("R") and nulls ("Ø"). Text columns are
    sent as indexes into per-column dictionaries ("ValueDicts").
    """
    try:
        result = payload["results"][0]["result"]
        data = result["data"]
    except (KeyError, IndexError, TypeError) as exc:
        raise SnsError(f"Unexpected querydata response: {json.dumps(payload)[:300]}") from exc

    dsr = data.get("dsr") or {}
    if "DS" not in dsr:
        # Query errors (a renamed column, a dropped table) arrive here.
        raise SnsError(f"querydata returned no data: {json.dumps(dsr or data, ensure_ascii=False)[:400]}")

    dataset = dsr["DS"][0]
    if dataset.get("RT"):
        logger.warning("Result was truncated at %d rows — some services may be missing", ROW_WINDOW)

    dictionaries = dataset.get("ValueDicts") or {}
    rows: list[list] = []
    schema: list[dict] = []
    previous: list = []

    for hierarchy in dataset.get("PH") or []:
        for row in hierarchy.get("DM0") or []:
            if "S" in row:
                schema = row["S"]
                previous = [None] * len(schema)
            repeated = row.get("R", 0)
            nulls = row.get("Ø", 0)
            values = iter(row.get("C", []))
            current = []
            for index, column in enumerate(schema):
                if repeated & (1 << index):
                    value = previous[index]
                elif nulls & (1 << index):
                    value = None
                else:
                    value = next(values, None)
                    if "DN" in column and isinstance(value, int):
                        value = dictionaries[column["DN"]][value]
                current.append(value)
            previous = current
            rows.append(current)
    return rows


def parse_hours(text: str, closed: bool) -> tuple[int, int] | None:
    """'08:00 - 24:00' -> (480, 1440). A closed day is listed as '-'."""
    match = _HOURS_RE.search(text or "")
    if match:
        h1, m1, h2, m2 = (int(group) for group in match.groups())
        start, end = h1 * 60 + m1, h2 * 60 + m2
        if end <= start:  # never seen, but an overnight range must not vanish
            end = 1440
        return start, min(end, 1440)
    if closed:
        return 0, 1440
    return None


def _local_timestamp(value) -> datetime | None:
    """Power BI serialises datetimes as epoch ms of the *local* wall clock."""
    try:
        return datetime.fromtimestamp(int(value) / 1000, timezone.utc).replace(tzinfo=None)
    except (TypeError, ValueError, OverflowError):
        return None


def to_slots(rows: list[list]) -> tuple[list[Slot], datetime | None]:
    index = {alias: position for position, (alias, _, _) in enumerate(COLUMNS)}
    slots: list[Slot] = []
    updated: datetime | None = None

    for row in rows:
        def get(alias: str):
            return row[index[alias]]

        try:
            day = datetime.strptime(str(get("day")), "%Y%m%d").date()
        except ValueError:
            logger.warning("Skipping a row with an unreadable date: %r", row)
            continue

        state = (get("state") or "").strip()
        state_id = int(get("state_id") or 0)
        hours = parse_hours(get("hours") or "", closed=state_id == 2 or "fechad" in state.casefold())
        if hours is None:
            logger.warning("Unreadable hours %r for %s — assuming all day", get("hours"), get("hospital"))
            hours = (0, 1440)

        kind = (get("kind") or "").strip()
        hospital = (get("hospital") or "").strip()
        slots.append(
            Slot(
                code=str(get("code") or f"{hospital}|{kind}"),
                region=(get("region") or "").strip(),
                uls=(get("uls") or "").strip(),
                hospital=hospital,
                kind=kind,
                day=day,
                start=hours[0],
                end=hours[1],
                state=state,
                state_id=state_id,
                note=(get("note") or "").strip(),
            )
        )
        stamp = _local_timestamp(get("updated"))
        if stamp and (updated is None or stamp > updated):
            updated = stamp

    return slots, updated


def _fetch_with(cfg: Config, key: str) -> tuple[list[Slot], datetime | None]:
    model_id, dataset, report = _model(cfg, key)
    url = f"{cfg.pbi_api}/public/reports/querydata?synchronous=true"
    payload = _json(_request(cfg, url, body=_query_body(model_id, dataset, report), key=key), "querydata")
    slots, updated = to_slots(decode_dsr(payload))
    if not slots:
        # An empty rota is a broken query, not a country with no ERs.
        raise SnsError("The report returned no schedule rows")
    return slots, updated


def fetch(cfg: Config) -> Snapshot:
    discovered = discover_key(cfg)
    keys = [discovered] + ([cfg.pbi_key] if cfg.pbi_key != discovered else [])

    error: SnsError | None = None
    for key in keys:
        try:
            slots, updated = _fetch_with(cfg, key)
            break
        except SnsError as exc:
            error = exc
            if key != keys[-1]:
                logger.warning("Report %s did not answer the rota query (%s) — trying %s", key, exc, keys[-1])
    else:
        assert error is not None
        raise error

    days = sorted({slot.day for slot in slots})
    services = len({slot.code for slot in slots})
    logger.info(
        "Fetched %d slots for %d services, %s to %s (data as of %s)",
        len(slots), services, days[0], days[-1], updated or "unknown",
    )
    return Snapshot(slots=slots, fetched_at=datetime.now(timezone.utc), updated_at=updated, days=days)
