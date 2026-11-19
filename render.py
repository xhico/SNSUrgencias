"""Briefing email: subject, plain-text and HTML bodies.

The subject is front-loaded for phone notifications, which cut off around 40
characters: your own hospitals first if any are restricted, then the national
counts. Bodies are table-based with inline styles, the only layout that
survives Gmail, Outlook and Apple Mail intact.
"""

from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import date, datetime
from itertools import groupby

from briefing import (
    STATUS_CLOSED,
    STATUS_OPEN,
    STATUS_PARTIAL,
    STATUS_REFERRED,
    Briefing,
    ServiceDay,
    UpcomingDay,
    span,
)
from config import VERSION, Config

WEEKDAYS = ["segunda-feira", "terça-feira", "quarta-feira", "quinta-feira", "sexta-feira", "sábado", "domingo"]
WEEKDAYS_SHORT = ["Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom"]
MONTHS = [
    "janeiro", "fevereiro", "março", "abril", "maio", "junho",
    "julho", "agosto", "setembro", "outubro", "novembro", "dezembro",
]

STATUS_COLOR = {
    STATUS_OPEN: "#067647",
    STATUS_REFERRED: "#6941C6",
    STATUS_PARTIAL: "#B54708",
    STATUS_CLOSED: "#B42318",
}

BRAND = "#1F7A4D"
BRAND_TINT = "#E8F3EC"  # section heading band
LINE = "#B8BFCA"  # row dividers and box borders: visible on white, lighter than text
FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI',Arial,sans-serif"
SNS24 = "808 24 24 24"


@dataclass
class Message:
    subject: str
    html_body: str
    text_body: str


def long_date(day: date) -> str:
    return f"{WEEKDAYS[day.weekday()].capitalize()}, {day.day} de {MONTHS[day.month - 1]}"


def short_date(day: date) -> str:
    return f"{WEEKDAYS_SHORT[day.weekday()]} {day:%d/%m}"


def _plural(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"


def _f(weight: int, size: int, color: str, extra: str = "") -> str:
    return f"font:{weight} {size}px/1.5 {FONT};color:{color};{extra}"


def _e(text: str) -> str:
    return html.escape(text or "")


# ─── Subject ─────────────────────────────────────────────────────────────────


def build_subject(b: Briefing) -> str:
    counts = b.counts
    watched_restricted = [s for s in b.watched if s.status != STATUS_OPEN]

    parts = []
    if watched_restricted:
        parts.append(f"{len(watched_restricted)} dos seus c/ restrições")
    if counts[STATUS_CLOSED]:
        parts.append(_plural(counts[STATUS_CLOSED], "fechada", "fechadas"))
    if counts[STATUS_PARTIAL]:
        parts.append(f"{counts[STATUS_PARTIAL]} c/ horário reduzido")
    if not parts:
        parts.append("sem restrições")

    if counts[STATUS_CLOSED] or any(s.status == STATUS_CLOSED for s in watched_restricted):
        icon = "🔴"
    elif watched_restricted or counts[STATUS_PARTIAL]:
        icon = "🟠"
    else:
        icon = "🟢"
    return f"{icon} Urgências SNS {b.day:%d/%m} · " + " · ".join(parts)


# ─── HTML ────────────────────────────────────────────────────────────────────


def _stat(label: str, value: int, color: str) -> str:
    dim = "" if value else "opacity:0.45;"
    return f"""
      <td width="33%" align="center" style="padding:12px 4px;{dim}">
        <div style="font:700 22px/1.1 {FONT};color:{color};">{value}</div>
        <div style="font:400 10px/1.4 {FONT};color:#667085;text-transform:uppercase;letter-spacing:.4px;padding-top:4px;">{_e(label)}</div>
      </td>"""


def _section(title: str, body: str, hint: str = "") -> str:
    """A titled block: tinted heading band with a brand bar, then its rows.

    The band is a table cell with a background and a left border, which every
    mail client renders; CSS pseudo-elements or flex would not survive Outlook.
    """
    hint_html = f'<div style="{_f(400, 12, "#475467", "padding-top:6px;")}">{_e(hint)}</div>' if hint else ""
    return f"""
    <tr><td style="padding:28px 24px 0;">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
        <tr><td style="background:{BRAND_TINT};border-left:4px solid {BRAND};border-radius:0 6px 6px 0;padding:9px 12px;font:700 13px/1.2 {FONT};color:#101828;text-transform:uppercase;letter-spacing:.6px;">{_e(title)}</td></tr>
      </table>
      {hint_html}
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin-top:4px;">{body}</table>
    </td></tr>"""


def _group_header(text: str) -> str:
    return f"""
        <tr><td style="padding:12px 0 2px;{_f(700, 12, BRAND)}">{_e(text)}</td></tr>"""


def km_text(service: ServiceDay) -> str:
    """'18 km', or '4,2 km' close by. Straight-line distance, not by road."""
    km = service.distance_km
    if km is None:
        return ""
    return f"{km:.0f} km" if km >= 10 else f"{km:.1f} km".replace(".", ",")


def _km_html(service: ServiceDay) -> str:
    """The distance, linked to the hospital on Google Maps."""
    if service.distance_km is None or not service.location:
        return ""
    lat, lon = service.location
    url = f"https://www.google.com/maps/search/?api=1&query={lat:.6f},{lon:.6f}"
    return f'<a href="{_e(url)}" style="color:#175CD3;text-decoration:none;">{_e(km_text(service))}</a>'


def _meta(*parts: str, km: str = "") -> str:
    """Grey detail line: escaped text parts, then the distance link if any."""
    text = " · ".join(_e(part) for part in parts if part)
    return f"{text} · {km}" if text and km else text or km


def _service_row(service: ServiceDay, detail: str, color: str, extra: str = "") -> str:
    where = _meta(service.short_kind, service.uls, km=_km_html(service))
    extra_html = f'<div style="{_f(400, 12, "#475467")}">{_e(extra)}</div>' if extra else ""
    return f"""
        <tr><td style="padding:8px 0;border-bottom:1px solid {LINE};">
          <div style="{_f(600, 13, "#101828", "line-height:1.4;")}">{_e(service.hospital)}</div>
          <div style="{_f(400, 12, "#667085")}">{where}</div>
          <div style="{_f(600, 12, color)}">{_e(detail)}</div>{extra_html}
        </td></tr>"""


def _hospital_block(services: list[ServiceDay]) -> str:
    """One hospital, one line per service: how a watched hospital is shown."""
    first = services[0]
    lines = []
    for service in services:
        notes = (
            f'<div style="{_f(400, 12, "#B54708")}">{_e(_notes_text(service))}</div>' if service.notes else ""
        )
        lines.append(
            f"""
            <tr>
              <td valign="top" width="34%" style="padding:3px 8px 3px 0;{_f(400, 12, "#475467")}">{_e(service.short_kind)}</td>
              <td valign="top" style="padding:3px 0;{_f(600, 12, STATUS_COLOR[service.status])}">{_e(service.describe_timeline())}{notes}</td>
            </tr>"""
        )
    return f"""
        <tr><td style="padding:8px 0;border-bottom:1px solid {LINE};">
          <div style="{_f(600, 13, "#101828", "line-height:1.4;")}">{_e(first.hospital)}</div>
          <div style="{_f(400, 12, "#667085", "padding-bottom:2px;")}">{_meta(first.uls, km=_km_html(first))}</div>
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0">{"".join(lines)}</table>
        </td></tr>"""


def _listing(b: Briefing, services: list[ServiceDay], row) -> str:
    """Nearest first when distances are known; otherwise grouped under region headers."""
    if b.by_distance:
        return "".join(row(service) for service in services)
    out = []
    for region, group in groupby(services, key=lambda s: s.region or "Sem região"):
        out.append(_group_header(region))
        out.extend(row(service) for service in group)
    return "".join(out)


def _day_heading(upcoming: UpcomingDay, label: str) -> str:
    """'Sexta-feira, 20 de novembro · 2 fechadas · 1 c/ horário reduzido'."""
    parts = []
    if closed := upcoming.count(STATUS_CLOSED):
        parts.append(_plural(closed, "fechada", "fechadas"))
    if partial := upcoming.count(STATUS_PARTIAL):
        parts.append(f"{partial} c/ horário reduzido")
    return " · ".join([label, *parts])


def _empty(text: str) -> str:
    return f'<tr><td style="padding:6px 0;{_f(400, 13, "#475467")}">{_e(text)}</td></tr>'


def _notes_text(service: ServiceDay) -> str:
    return " · ".join(f"{s.note} ({span(s.start, s.end)})" for s in service.notes)


def _sections(b: Briefing, cfg: Config) -> list[str]:
    sections = []

    if b.watched:
        rows = "".join(
            _hospital_block(list(group)) for _, group in groupby(b.watched, key=lambda s: (s.hospital, s.uls))
        )
        sections.append(_section("Os seus hospitais", rows))
    elif cfg.watch:
        sections.append(
            _section("Os seus hospitais", _empty(f"Nenhum serviço hoje corresponde a: {', '.join(cfg.watch)}"))
        )

    if b.changes:
        rows = "".join(
            _service_row(c.service, c.after, STATUS_COLOR[c.service.status]) for c in b.changes
        )
        sections.append(_section("Mudanças desde o último resumo", rows))

    closed = b.by_status(STATUS_CLOSED, STATUS_PARTIAL)
    sections.append(
        _section(
            "Fechadas ou com horário reduzido",
            _listing(b, closed, lambda s: _service_row(s, s.describe_restrictions(), STATUS_COLOR[s.status]))
            if closed
            else _empty("Nenhuma urgência fechada hoje."),
            "Horas sem serviço escalado contam como fechada.",
        )
    )

    notes = b.notes
    if notes:
        rows = "".join(_service_row(s, _notes_text(s), "#B54708") for s in notes)
        sections.append(_section("Avisos", rows))

    if b.upcoming:
        rows = []
        for upcoming in b.upcoming:
            rows.append(_group_header(_day_heading(upcoming, long_date(upcoming.day))))
            if not upcoming.services:
                rows.append(_empty("Sem restrições."))
            for s in upcoming.services:
                rows.append(_service_row(s, s.describe_restrictions(), STATUS_COLOR[s.status]))
        sections.append(
            _section("Próximos dias", "".join(rows), "Fechadas ou com horário reduzido em cada dia.")
        )

    if cfg.include_open:
        open_all_day = b.by_status(STATUS_OPEN)
        rows = _listing(b, open_all_day, lambda s: _service_row(s, s.describe_timeline(), STATUS_COLOR[s.status]))
        sections.append(_section("Abertas sem restrições", rows or _empty("Nenhuma.")))

    return sections


def _shell(title: str, subtitle: str, inner: str, footer: str, accent: str = BRAND) -> str:
    return f"""<!doctype html>
<html lang="pt"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#F2F4F7;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#F2F4F7;padding:24px 12px;">
<tr><td align="center">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:600px;background:#FFFFFF;border-radius:14px;overflow:hidden;box-shadow:0 1px 3px rgba(16,24,40,.1);">
    <tr><td style="background:{accent};padding:22px 24px;">
      <div style="font:700 12px/1 {FONT};color:#FFFFFF;text-transform:uppercase;letter-spacing:1.2px;opacity:.8;">🏥&nbsp;&nbsp;Urgências SNS</div>
      <div style="font:700 22px/1.25 {FONT};color:#FFFFFF;padding-top:6px;">{_e(title)}</div>
      <div style="font:400 13px/1.5 {FONT};color:#FFFFFF;opacity:.85;padding-top:2px;">{_e(subtitle)}</div>
    </td></tr>
    {inner}
    <tr><td style="padding:20px 24px 0;"></td></tr>
    <tr><td style="padding:14px 24px;background:#F9FAFB;border-top:1px solid {LINE};font:400 11px/1.6 {FONT};color:#98A2B3;">
      {footer}
    </td></tr>
  </table>
</td></tr>
</table>
</body></html>"""


DISTANCE_NOTE = "Distâncias em linha reta a partir de casa, não por estrada."


def _footer(cfg: Config) -> str:
    distance = f"{DISTANCE_NOTE}<br>" if cfg.home else ""
    return (
        f"<strong>Antes de se deslocar a uma urgência, ligue SNS 24 ({SNS24}).</strong> "
        "Em emergência, 112.<br>"
        f"{distance}"
        f'Fonte: <a href="{_e(cfg.page_url)}" style="color:#667085;">Escalas de Urgências do SNS</a> '
        f"(SPMS). SNS Urgências v{VERSION}."
    )


def _filter_parts(cfg: Config) -> list[str]:
    parts = []
    if cfg.max_distance_km:
        parts.append(f"Até {cfg.max_distance_km:g} km de casa")
    if cfg.regions:
        parts.append("Regiões: " + ", ".join(cfg.regions))
    if cfg.types:
        parts.append("Tipos: " + ", ".join(cfg.types))
    return parts


def _subtitle(b: Briefing) -> str:
    stamp = f"dados de {b.updated_at:%d/%m %H:%M}" if b.updated_at else "hora dos dados desconhecida"
    scope = f"{_plural(len(b.services), 'serviço', 'serviços')}"
    return f"{scope} · {stamp}"


def build_html(b: Briefing, cfg: Config) -> str:
    counts = b.counts
    stats = f"""
    <tr><td style="padding:16px 24px 0;">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border:1px solid {LINE};border-radius:10px;">
        <tr>
          {_stat("Abertas 24h", counts[STATUS_OPEN], STATUS_COLOR[STATUS_OPEN])}
          {_stat("Horário reduzido", counts[STATUS_PARTIAL], STATUS_COLOR[STATUS_PARTIAL])}
          {_stat("Fechadas", counts[STATUS_CLOSED], STATUS_COLOR[STATUS_CLOSED])}
        </tr>
      </table>
    </td></tr>"""

    filters = _filter_parts(cfg)
    filter_html = (
        f'<tr><td style="padding:8px 24px 0;{_f(400, 12, "#667085")}">Filtro · {_e(" · ".join(filters))}</td></tr>'
        if filters
        else ""
    )

    warning = ""
    if b.missing_today:
        warning = (
            f'<tr><td style="padding:16px 24px 0;{_f(600, 13, "#B42318")}">'
            "O SNS ainda não publicou a escala de hoje. Os dias abaixo são os que estão disponíveis.</td></tr>"
        )

    inner = stats + filter_html + warning + "".join(_sections(b, cfg))
    return _shell(long_date(b.day), _subtitle(b), inner, _footer(cfg))


# ─── Plain text ──────────────────────────────────────────────────────────────


def _name(service: ServiceDay) -> str:
    km = km_text(service)
    return f"{service.hospital} ({km})" if km else service.hospital


def _text_rows(b: Briefing, services: list[ServiceDay], detail) -> list[str]:
    if b.by_distance:
        return [f"  {_name(s)} — {s.short_kind}: {detail(s)}" for s in services]
    lines = []
    for region, group in groupby(services, key=lambda s: s.region or "Sem região"):
        lines.append(f"  {region}")
        for service in group:
            lines.append(f"    {_name(service)} — {service.short_kind}: {detail(service)}")
    return lines


def build_text(b: Briefing, cfg: Config) -> str:
    counts = b.counts
    lines = [
        f"URGÊNCIAS SNS — {long_date(b.day)}",
        _subtitle(b),
        "",
        f"Abertas 24h: {counts[STATUS_OPEN]} · Horário reduzido: {counts[STATUS_PARTIAL]} · "
        f"Fechadas: {counts[STATUS_CLOSED]}",
    ]
    if _filter_parts(cfg):
        lines.append("Filtro: " + " · ".join(_filter_parts(cfg)))
    if b.missing_today:
        lines += ["", "! O SNS ainda não publicou a escala de hoje."]

    if b.watched:
        lines += ["", "OS SEUS HOSPITAIS"]
        for _, group in groupby(b.watched, key=lambda s: s.hospital):
            group = list(group)
            lines.append(f"  {_name(group[0])}")
            for s in group:
                lines.append(f"    {s.short_kind}: {s.describe_timeline()}")
                if s.notes:
                    lines.append(f"      ! {_notes_text(s)}")

    if b.changes:
        lines += ["", "MUDANÇAS DESDE O ÚLTIMO RESUMO"]
        for c in b.changes:
            lines.append(f"  {_name(c.service)} — {c.service.short_kind}: {c.after}")

    closed = b.by_status(STATUS_CLOSED, STATUS_PARTIAL)
    lines += ["", "FECHADAS OU COM HORÁRIO REDUZIDO"]
    lines += _text_rows(b, closed, lambda s: s.describe_restrictions()) if closed else ["  Nenhuma."]

    if b.notes:
        lines += ["", "AVISOS"]
        lines += [f"  {_name(s)} — {s.short_kind}: {_notes_text(s)}" for s in b.notes]

    if b.upcoming:
        lines += ["", "PRÓXIMOS DIAS"]
        for upcoming in b.upcoming:
            lines.append(f"  {_day_heading(upcoming, short_date(upcoming.day))}")
            if not upcoming.services:
                lines.append("    Sem restrições.")
            lines += [f"    {_name(s)} — {s.short_kind}: {s.describe_restrictions()}" for s in upcoming.services]

    if cfg.include_open:
        lines += ["", "ABERTAS SEM RESTRIÇÕES"]
        lines += _text_rows(b, b.by_status(STATUS_OPEN), lambda s: s.describe_timeline())

    lines += ["", f"Antes de se deslocar a uma urgência, ligue SNS 24 ({SNS24}). Em emergência, 112."]
    if cfg.home:
        lines.append(DISTANCE_NOTE)
    lines.append(f"Fonte: {cfg.page_url}")
    return "\n".join(lines)


def build_message(b: Briefing, cfg: Config) -> Message:
    return Message(subject=build_subject(b), html_body=build_html(b, cfg), text_body=build_text(b, cfg))


# ─── Failure ─────────────────────────────────────────────────────────────────


def build_failure_message(cfg: Config, day: date, error: str, since: datetime) -> Message:
    """Sent instead of a briefing when the rota could not be fetched at all.

    A briefing that silently fails to arrive looks like a mail problem, or
    like nothing to report; this one says plainly that today's is missing.
    """
    note = (
        "Não foi possível obter as escalas de urgência do SNS para o resumo de hoje. "
        f"O serviço tentou repetidamente desde as {since:%H:%M} e voltará a tentar no próximo resumo."
    )
    inner = f"""
    <tr><td style="padding:20px 24px 0;{_f(400, 14, "#344054")}">{_e(note)}</td></tr>
    <tr><td style="padding:12px 24px 0;">
      <div style="background:#F9FAFB;border:1px solid {LINE};border-radius:10px;padding:12px 14px;font:400 12px/1.5 ui-monospace,Menlo,Consolas,monospace;color:#475467;">{_e(error)}</div>
    </td></tr>
    <tr><td style="padding:12px 24px 0;{_f(400, 13, "#475467")}">
      Pode consultar a escala diretamente em <a href="{_e(cfg.page_url)}" style="color:#175CD3;">sns.gov.pt</a>.
    </td></tr>"""
    html_body = _shell(long_date(day), "Resumo indisponível", inner, _footer(cfg), accent="#B54708")
    text_body = f"URGÊNCIAS SNS — {long_date(day)}\n\n{note}\n\nErro: {error}\n\nFonte: {cfg.page_url}"
    return Message(subject=f"⚠️ Urgências SNS {day:%d/%m} · resumo indisponível", html_body=html_body, text_body=text_body)
