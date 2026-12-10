"""Turn raw rota slots into a briefing: today and tomorrow, hospital by hospital.

The unit underneath is a *service*: one emergency type at one hospital (the
paediatric ER at Hospital Santa Maria, say). For each service and day the
slots are laid end to end across 00:00-24:00, and any hour no slot covers is
a gap — the service is not running then. That is how the report expresses
part-time services: Caldas da Rainha listed only "09:00 - 24:00" is closed
overnight, even though no slot says "Fechada".

The briefing then groups services by hospital, one row per service with
today and tomorrow side by side.
"""

from __future__ import annotations

import unicodedata
from collections import Counter
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from config import Config
from sns import Slot, Snapshot

DAY_MINUTES = 1440

# Segment kinds, mildest first.
OPEN, REFERRED, CLOSED = "open", "referred", "closed"

# Day status, by severity. A service counts once, under its worst status.
STATUS_OPEN, STATUS_REFERRED, STATUS_PARTIAL, STATUS_CLOSED = "open", "referred", "partial", "closed"
STATUS_ORDER = [STATUS_OPEN, STATUS_REFERRED, STATUS_PARTIAL, STATUS_CLOSED]
RESTRICTED = (STATUS_CLOSED, STATUS_PARTIAL)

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

# ISO date -> {"Hospital — Tipo": what the email says about it that day}.
Fingerprint = dict[str, dict[str, str]]
KEY_SEP = " — "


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

    def describe_notes(self) -> str:
        """Each remark once, with all its hours: '… sem vagas 00:00–03:00, 03:15–11:15'."""
        by_note: dict[str, list[str]] = {}
        for segment in self.notes:
            by_note.setdefault(segment.note, []).append(span(segment.start, segment.end))
        return " · ".join(f"{note} {', '.join(spans)}" for note, spans in by_note.items())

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
        """Whole day: 'Aberta · 24h', or each stretch with its hours."""
        line = self.timeline
        if self.status == STATUS_CLOSED:
            return "Fechada todo o dia"
        if len(line) == 1 and line[0].start == 0 and line[0].end == DAY_MINUTES:
            return f"{line[0].label} · 24h"
        return " · ".join(f"{s.label} {span(s.start, s.end)}" for s in line)

    def describe(self) -> str:
        """What one cell of the email says about this service on this day.

        Closures read best as what is left ('Aberta só 09:00–24:00'); anything
        else as its day ('Contacto prévio (SNS 24) · 24h').
        """
        return self.describe_restrictions() if self.status in RESTRICTED else self.describe_timeline()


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
class Row:
    """One service at one hospital, today and tomorrow side by side."""

    kind: str
    today: ServiceDay | None
    tomorrow: ServiceDay | None

    @property
    def same(self) -> bool:
        """Both days read identically, so the email can say it once."""
        return (
            self.today is not None
            and self.tomorrow is not None
            and self.today.describe() == self.tomorrow.describe()
        )


@dataclass
class Hospital:
    name: str
    uls: str
    region: str
    sample: ServiceDay  # any of its services: carries location, distance and sort order
    rows: list[Row] = field(default_factory=list)


@dataclass
class Briefing:
    day: date
    tomorrow: date
    generated_at: datetime
    updated_at: datetime | None
    watched: list[Hospital]  # the SNS_WATCH hospitals, wherever they are
    others: list[Hospital]  # every other hospital inside the filters
    services: list[ServiceDay]  # today, inside the filters: what the subject counts
    tomorrow_services: list[ServiceDay]  # the same for tomorrow
    fingerprint: Fingerprint = field(default_factory=dict)  # what the email says, for change checks
    # The SNS_CHECK_NEAREST hospitals of the email closest to home, nearest
    # first: only their changes trigger an update. Empty means every hospital.
    nearest: list[str] = field(default_factory=list)
    filtered: bool = False
    missing_today: bool = False
    by_distance: bool = False  # hospitals are nearest-first rather than by region

    @staticmethod
    def _count(services: list[ServiceDay]) -> dict[str, int]:
        counts = Counter(s.status for s in services)
        return {status: counts.get(status, 0) for status in STATUS_ORDER}

    @property
    def counts(self) -> dict[str, int]:
        return self._count(self.services)

    @property
    def tomorrow_counts(self) -> dict[str, int]:
        return self._count(self.tomorrow_services)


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
        if not self.watch:
            return False
        haystack = f"{normalize(service.hospital)} | {normalize(service.uls)}"
        return any(term in haystack for term in self.watch)


_KIND_FILLER = {"urgencia", "e", "de", "da", "do"}


def _kind_words(kind: str) -> frozenset[str]:
    return frozenset(w for w in normalize(kind).replace("-", " ").split() if w not in _KIND_FILLER)


def pair_split_services(rows: list[Row]) -> list[Row]:
    """Line up a combined service on one day with its split halves on the other.

    Hospitals switch between one "Obstétrica e Ginecológica" urgency and two
    separate ones from day to day, each under its own code, and sometimes
    hand over mid-day so both exist on the same day. Left alone that gives
    half-empty rows; the combined service covers both halves, so it fills
    each half's empty day, the closest wider kind first.

    A combined row is dropped only when it filled two or more halves and has
    nothing of its own left to say (it exists on just the one day it lent).
    One that also runs on the other day, or filled a single half, is kept,
    so no hours go missing.
    """
    used: Counter[int] = Counter()
    for side, other in (("today", "tomorrow"), ("tomorrow", "today")):
        lenders = [r for r in rows if getattr(r, side) is not None]
        for row in rows:
            if getattr(row, side) is not None or getattr(row, other) is None:
                continue
            words = _kind_words(row.kind)
            wider = [c for c in lenders if c is not row and _kind_words(c.kind) > words]
            if wider:
                lender = min(wider, key=lambda c: len(_kind_words(c.kind)))
                setattr(row, side, getattr(lender, side))
                used[id(lender)] += 1
    return [r for r in rows if not (used[id(r)] >= 2 and (r.today is None or r.tomorrow is None))]


def group_hospitals(
    today: dict[str, ServiceDay],
    tomorrow: dict[str, ServiceDay],
    pick_service: Callable[[ServiceDay], bool],
) -> list[Hospital]:
    """Every picked service on either day, grouped by hospital; hospitals nearest first."""
    hospitals: dict[str, Hospital] = {}
    for code in set(today) | set(tomorrow):
        t, m = today.get(code), tomorrow.get(code)
        service = t or m
        if not pick_service(service):
            continue
        hospital = hospitals.setdefault(
            service.hospital, Hospital(service.hospital, service.uls, service.region, service)
        )
        hospital.rows.append(Row(service.short_kind, t, m))

    for hospital in hospitals.values():
        hospital.rows = sorted(pair_split_services(hospital.rows), key=lambda r: normalize(r.kind))
    return sorted(hospitals.values(), key=lambda h: sort_key(h.sample))


def _place(days: dict[date, dict[str, ServiceDay]], locate: Locate) -> None:
    """Attach coordinates and distance from home to every service on every day."""
    found: dict[str, tuple[tuple[float, float], float] | None] = {}
    for services in days.values():
        for service in services.values():
            if service.hospital not in found:
                found[service.hospital] = locate(service.hospital)
            if found[service.hospital]:
                service.location, service.distance_km = found[service.hospital]


def fingerprint_of(services_by_day: dict[date, list[ServiceDay]]) -> Fingerprint:
    """What an email says about each service on each date, as plain text.

    {"2026-12-09": {"Hospital Santa Maria — Obstétrica": "Contacto prévio (SNS 24) · 24h"}, …}

    It is built from the services themselves, not from the email's rows, so
    it does not depend on which other day a row was paired with, and it
    leaves out the data timestamp, which moves every refresh whether or not
    anything else did.
    """
    out: Fingerprint = {}
    for day, services in services_by_day.items():
        entries: dict[str, str] = {}
        for service in services:
            key = f"{service.hospital}{KEY_SEP}{service.short_kind}"
            if key in entries:  # two codes, one name: keep both apart
                key = f"{key} [{service.code}]"
            text = service.describe()
            if service.notes:
                text += f" | {service.describe_notes()}"
            entries[key] = text
        out[day.isoformat()] = entries
    return out


def key_hospital(key: str) -> str:
    """The hospital a fingerprint key belongs to. Hospital names use '-', never '—'."""
    return key.split(KEY_SEP, 1)[0]


def changes_since(sent: Fingerprint, current: Fingerprint, hospitals: Collection[str] | None = None) -> list[str]:
    """What differs between two fingerprints, on the dates both cover.

    Only shared dates are compared: after midnight the last email's
    "tomorrow" is today, and the new tomorrow it never covered is not a
    change. A service that appears, disappears or reads differently on a
    shared date is. With `hospitals`, only those hospitals' services count.
    """
    changed = []
    for day in sorted(set(sent) & set(current)):
        before, after = sent[day], current[day]
        for key in sorted(set(before) | set(after)):
            if hospitals is not None and key_hospital(key) not in hospitals:
                continue
            if before.get(key) != after.get(key):
                changed.append(f"{day} {key}: {before.get(key, '—')} → {after.get(key, '—')}")
    return changed


def nearest_hospitals(services: Iterable[ServiceDay], count: int) -> list[str]:
    """The `count` hospitals closest to home among these services, nearest first.

    Hospitals without a known distance are left out: nearness cannot be
    guessed, and the locator has already logged them.
    """
    distance: dict[str, float] = {}
    for service in services:
        if service.distance_km is not None:
            distance.setdefault(service.hospital, service.distance_km)
    return sorted(distance, key=lambda name: (distance[name], normalize(name)))[:count]


def build(
    cfg: Config,
    snapshot: Snapshot,
    today: date,
    now: datetime,
    locate: Locate | None = None,
) -> Briefing:
    days = build_days(snapshot.slots)
    if locate:
        _place(days, locate)
    filters = Filters(cfg)

    tomorrow = today + timedelta(days=1)
    todays, tomorrows = days.get(today, {}), days.get(tomorrow, {})

    def others_service(service: ServiceDay) -> bool:
        return not filters.watched(service) and filters.keep(service)

    def in_email(service: ServiceDay) -> bool:
        return filters.watched(service) or filters.keep(service)

    in_scope = [s for s in (*todays.values(), *tomorrows.values()) if in_email(s)]

    # Every email carries the whole of today and tomorrow: every service of
    # every hospital in scope, open or not, never only what is restricted.
    return Briefing(
        day=today,
        tomorrow=tomorrow,
        generated_at=now,
        updated_at=snapshot.updated_at,
        watched=group_hospitals(todays, tomorrows, filters.watched),
        others=group_hospitals(todays, tomorrows, others_service),
        services=sorted((s for s in todays.values() if filters.keep(s)), key=sort_key),
        tomorrow_services=sorted((s for s in tomorrows.values() if filters.keep(s)), key=sort_key),
        fingerprint=fingerprint_of({
            today: [s for s in todays.values() if in_email(s)],
            tomorrow: [s for s in tomorrows.values() if in_email(s)],
        }),
        nearest=nearest_hospitals(in_scope, cfg.check_nearest) if locate and cfg.check_nearest else [],
        filtered=filters.active,
        missing_today=not todays,
        by_distance=locate is not None,
    )
