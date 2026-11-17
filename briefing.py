"""Turn raw rota slots into a briefing: what is closed, restricted or changing.

The unit throughout is a *service*: one emergency type at one hospital (the
paediatric ER at Hospital Santa Maria, say). For each service and day the
slots are laid end to end across 00:00-24:00, and any hour no slot covers is
a gap — the service is not running then. That is how the report expresses
part-time services: Caldas da Rainha listed only "09:00 - 24:00" is closed
overnight, even though no slot says "Fechada".
"""

from __future__ import annotations

import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime

from config import Config
from sns import Slot, Snapshot

DAY_MINUTES = 1440

# Segment kinds, mildest first.
OPEN, REFERRED, CLOSED = "open", "referred", "closed"

# Day status, by severity. A service counts once, under its worst status.
STATUS_OPEN, STATUS_REFERRED, STATUS_PARTIAL, STATUS_CLOSED = "open", "referred", "partial", "closed"
STATUS_ORDER = [STATUS_OPEN, STATUS_REFERRED, STATUS_PARTIAL, STATUS_CLOSED]

# Id Estado in the dataset. Labels are the dashboard's own wording.
STATE_KIND = {1: OPEN, 2: CLOSED, 3: OPEN, 4: REFERRED, 5: OPEN}
STATE_LABEL = {
    1: "Aberta",
    2: "Fechada",
    3: "Contacto prévio (SNS 24)",
    4: "Só via CODU/INEM",
    5: "Aberta (novo modelo)",
}
# Hours no slot covers. The dashboard just leaves them out; to someone deciding
# where to go they are simply closed, and an explicit "Fechada" slot reads the
# same, so adjacent stretches of either merge into one.
GAP_LABEL = "Fechada"

REGION_ORDER = ["Norte", "Centro", "Lisboa e Vale do Tejo", "Alentejo", "Algarve"]

# hospital name -> ((lat, lon), km from home), or None when it cannot be located.
Locate = Callable[[str], "tuple[tuple[float, float], float] | None"]


def normalize(text: str) -> str:
    """Case- and accent-insensitive form, so 'pediatrica' matches 'Pediátrica'."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold().strip()


def short_kind(kind: str) -> str:
    """'Urgência Pediátrica' -> 'Pediátrica'. Every type starts the same way."""
    return kind.removeprefix("Urgência ").strip() or kind


def hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def span(start: int, end: int) -> str:
    return f"{hhmm(start)}–{hhmm(end)}"


def _kind_of(slot: Slot) -> str:
    if slot.state_id in STATE_KIND:
        return STATE_KIND[slot.state_id]
    folded = normalize(slot.state)
    if "fechad" in folded:
        return CLOSED
    if "referenciad" in folded:
        return REFERRED
    return OPEN


def _label_of(slot: Slot) -> str:
    return STATE_LABEL.get(slot.state_id) or slot.state or "Desconhecido"


@dataclass(frozen=True)
class Segment:
    start: int
    end: int
    kind: str
    label: str
    note: str = ""


@dataclass
class ServiceDay:
    code: str
    region: str
    uls: str
    hospital: str
    kind: str
    day: date
    segments: list[Segment]
    # Filled in when HOME_CENTER_* is set and the hospital could be located.
    location: tuple[float, float] | None = None
    distance_km: float | None = None

    @property
    def short_kind(self) -> str:
        return short_kind(self.kind)

    @property
    def status(self) -> str:
        kinds = {segment.kind for segment in self.segments}
        if kinds == {CLOSED}:
            return STATUS_CLOSED
        if CLOSED in kinds:
            return STATUS_PARTIAL
        if REFERRED in kinds:
            return STATUS_REFERRED
        return STATUS_OPEN

    @property
    def restrictions(self) -> list[Segment]:
        """Non-open stretches, adjacent ones of the same kind merged."""
        merged: list[Segment] = []
        for segment in self.segments:
            if segment.kind == OPEN:
                continue
            if merged and merged[-1].kind == segment.kind and merged[-1].end == segment.start:
                last = merged[-1]
                merged[-1] = Segment(last.start, segment.end, last.kind, last.label)
            else:
                merged.append(Segment(segment.start, segment.end, segment.kind, segment.label))
        return merged

    @property
    def timeline(self) -> list[Segment]:
        """Every stretch of the day, adjacent identical labels merged, notes dropped."""
        merged: list[Segment] = []
        for segment in self.segments:
            if merged and merged[-1].label == segment.label and merged[-1].end == segment.start:
                last = merged[-1]
                merged[-1] = Segment(last.start, segment.end, last.kind, last.label)
            else:
                merged.append(Segment(segment.start, segment.end, segment.kind, segment.label))
        return merged

    @property
    def notes(self) -> list[Segment]:
        """Remarks with their hours, back-to-back stretches of one remark merged."""
        merged: list[Segment] = []
        for segment in self.segments:
            if not segment.note:
                continue
            if merged and merged[-1].note == segment.note and merged[-1].end == segment.start:
                last = merged[-1]
                merged[-1] = Segment(last.start, segment.end, last.kind, last.label, last.note)
            else:
                merged.append(segment)
        return merged

    def open_window(self) -> tuple[int, int] | None:
        """The single stretch the service is reachable, when there is exactly one."""
        reachable = [s for s in self.segments if s.kind != CLOSED]
        if not reachable:
            return None
        for before, after in zip(reachable, reachable[1:]):
            if before.end != after.start:
                return None
        return reachable[0].start, reachable[-1].end

    def describe_restrictions(self) -> str:
        """'Aberta só 08:30–20:00', or 'Só via CODU/INEM 00:00–08:00, 22:00–24:00'."""
        if self.status == STATUS_CLOSED:
            return "Fechada todo o dia"
        restrictions = self.restrictions
        window = self.open_window()
        if window and all(s.kind == CLOSED for s in restrictions):
            return f"Aberta só {span(*window)}"
        by_label: dict[str, list[str]] = {}
        for s in restrictions:
            by_label.setdefault(s.label, []).append(span(s.start, s.end))
        return " · ".join(f"{label} {', '.join(spans)}" for label, spans in by_label.items())

    def describe_timeline(self) -> str:
        """Whole day: 'Aberta 24h', or each stretch with its hours."""
        line = self.timeline
        if self.status == STATUS_CLOSED:
            return "Fechada todo o dia"
        if len(line) == 1 and line[0].start == 0 and line[0].end == DAY_MINUTES:
            return f"{line[0].label} · 24h"
        return " · ".join(f"{s.label} {span(s.start, s.end)}" for s in line)

    def signature(self) -> tuple:
        """What the day looks like, for spotting changes from one day to the next."""
        return tuple((s.start, s.end, s.kind) for s in self.restrictions)


def _build_segments(slots: list[Slot]) -> list[Segment]:
    """Lay the day's slots across 00:00-24:00, filling uncovered time with gaps."""
    segments: list[Segment] = []
    cursor = 0
    for slot in sorted(slots, key=lambda s: (s.start, s.end)):
        start = max(slot.start, cursor)
        if start > cursor:
            segments.append(Segment(cursor, start, CLOSED, GAP_LABEL))
        if slot.end > start:
            segments.append(Segment(start, slot.end, _kind_of(slot), _label_of(slot), slot.note))
            cursor = slot.end
    if cursor < DAY_MINUTES:
        segments.append(Segment(cursor, DAY_MINUTES, CLOSED, GAP_LABEL))
    return segments


def build_days(slots: list[Slot]) -> dict[date, dict[str, ServiceDay]]:
    grouped: dict[tuple[date, str], list[Slot]] = {}
    for slot in slots:
        grouped.setdefault((slot.day, slot.code), []).append(slot)

    days: dict[date, dict[str, ServiceDay]] = {}
    for (day, code), items in grouped.items():
        first = items[0]
        days.setdefault(day, {})[code] = ServiceDay(
            code=code,
            region=first.region,
            uls=first.uls,
            hospital=first.hospital,
            kind=first.kind,
            day=day,
            segments=_build_segments(items),
        )
    return days


def sort_key(service: ServiceDay) -> tuple:
    """Nearest first when distances are known, otherwise by region (north to south)."""
    if service.distance_km is not None:
        return 0, service.distance_km, normalize(service.hospital), normalize(service.kind)
    region = REGION_ORDER.index(service.region) if service.region in REGION_ORDER else len(REGION_ORDER)
    return 1, region, normalize(service.uls), normalize(service.hospital), normalize(service.kind)


@dataclass
class Change:
    service: ServiceDay
    before: str
    after: str


@dataclass
class Upcoming:
    day: date
    service: ServiceDay
    text: str


@dataclass
class Briefing:
    day: date
    generated_at: datetime
    updated_at: datetime | None
    services: list[ServiceDay]  # today, after region/type filters
    watched: list[ServiceDay]  # today, matched by SNS_WATCH (ignores filters)
    upcoming: list[Upcoming] = field(default_factory=list)
    changes: list[Change] = field(default_factory=list)
    filtered: bool = False
    missing_today: bool = False
    by_distance: bool = False  # lists are nearest-first rather than grouped by region

    def by_status(self, *statuses: str) -> list[ServiceDay]:
        return [s for s in self.services if s.status in statuses]

    @property
    def counts(self) -> dict[str, int]:
        return {status: len(self.by_status(status)) for status in STATUS_ORDER}

    @property
    def notes(self) -> list[ServiceDay]:
        """Services with a remark today ('Bloco de partos sem vagas'), filters applied."""
        seen = {s.code for s in self.services}
        extra = [s for s in self.watched if s.code not in seen]
        return [s for s in self.services + extra if s.notes]


class Filters:
    def __init__(self, cfg: Config) -> None:
        self.regions = [normalize(x) for x in cfg.regions]
        self.types = [normalize(x) for x in cfg.types]
        self.watch = [normalize(x) for x in cfg.watch]
        self.max_distance = cfg.max_distance_km

    @property
    def active(self) -> bool:
        return bool(self.regions or self.types or self.max_distance)

    def keep(self, service: ServiceDay) -> bool:
        if self.regions and not any(term in normalize(service.region) for term in self.regions):
            return False
        if self.types and not any(term in normalize(service.kind) for term in self.types):
            return False
        # Inside the radius means located and near; an unlocatable hospital is
        # left out rather than guessed at (it is logged by the locator).
        if self.max_distance and (service.distance_km is None or service.distance_km > self.max_distance):
            return False
        return True

    def watched(self, service: ServiceDay) -> bool:
        haystack = f"{normalize(service.hospital)} | {normalize(service.uls)}"
        return any(term in haystack for term in self.watch)


def _upcoming(cfg: Config, days: dict[date, dict[str, ServiceDay]], today: date, keep) -> list[Upcoming]:
    """Day-over-day changes in the coming days: closures starting, services reopening."""
    if cfg.days_ahead <= 0:
        return []

    future = sorted(day for day in days if day > today)[: cfg.days_ahead]
    out: list[Upcoming] = []
    previous = days.get(today, {})
    for day in future:
        current = days[day]
        for code, service in current.items():
            if not keep(service):
                continue
            before = previous.get(code)
            if before is not None and before.signature() == service.signature():
                continue
            if service.status == STATUS_OPEN:
                if before is None or before.status == STATUS_OPEN:
                    continue  # open and was open (or simply new): nothing to say
                text = f"Sem restrições · {service.describe_timeline()}"
            else:
                text = service.describe_restrictions()
            out.append(Upcoming(day, service, text))
        # Services missing from a day are deliberately not reported: hospitals
        # routinely split one code into two (obstetrics and gynaecology) or
        # merge them back, so absence is almost always a relabelling.
        previous = current
    out.sort(key=lambda item: (item.day, sort_key(item.service)))
    return out


def _changes(services: list[ServiceDay], previous: dict[str, dict]) -> list[Change]:
    """Status changes since the last briefing that was sent."""
    if not previous:
        return []
    out = []
    for service in services:
        before = previous.get(service.code)
        if not before:
            continue
        now = summary_of(service)
        if before.get("summary") != now:
            out.append(Change(service, before.get("summary") or "?", now))
    return out


def summary_of(service: ServiceDay) -> str:
    return service.describe_restrictions() if service.status != STATUS_OPEN else "Sem restrições"


def _place(days: dict[date, dict[str, ServiceDay]], locate: Locate) -> None:
    """Attach coordinates and distance from home to every service on every day."""
    found: dict[str, tuple[tuple[float, float], float] | None] = {}
    for services in days.values():
        for service in services.values():
            if service.hospital not in found:
                found[service.hospital] = locate(service.hospital)
            if found[service.hospital]:
                service.location, service.distance_km = found[service.hospital]


def build(
    cfg: Config,
    snapshot: Snapshot,
    today: date,
    now: datetime,
    previous: dict[str, dict],
    locate: Locate | None = None,
) -> Briefing:
    days = build_days(snapshot.slots)
    if locate:
        _place(days, locate)
    filters = Filters(cfg)
    todays = days.get(today, {})

    services = sorted((s for s in todays.values() if filters.keep(s)), key=sort_key)
    watched = sorted((s for s in todays.values() if filters.watch and filters.watched(s)), key=sort_key)

    def keep_upcoming(service: ServiceDay) -> bool:
        return filters.keep(service) or (bool(filters.watch) and filters.watched(service))

    return Briefing(
        day=today,
        generated_at=now,
        updated_at=snapshot.updated_at,
        services=services,
        watched=watched,
        upcoming=_upcoming(cfg, days, today, keep_upcoming),
        changes=_changes(_union(services, watched), previous),
        filtered=filters.active,
        missing_today=not todays,
        by_distance=locate is not None,
    )


def _union(first: list[ServiceDay], second: list[ServiceDay]) -> list[ServiceDay]:
    seen: set[str] = set()
    out = []
    for service in first + second:
        if service.code not in seen:
            seen.add(service.code)
            out.append(service)
    return sorted(out, key=sort_key)


def remember(briefing: Briefing) -> dict[str, dict]:
    """What to persist so the next briefing can say what changed."""
    return {
        service.code: {
            "hospital": service.hospital,
            "kind": service.kind,
            "status": service.status,
            "summary": summary_of(service),
        }
        for service in _union(briefing.services, briefing.watched)
    }
