"""Briefing email: subject, plain-text and HTML bodies.

The email covers today and tomorrow only, grouped by hospital: every hospital
in scope is one block, every one of its services one row with a "Hoje" and
an "Amanhã" column, merged into one cell when both days read the same.

The subject carries the counts for both days, so the overview lives in the
inbox and the notification. Bodies are table-based with inline styles, the
only layout that survives Gmail, Outlook and Apple Mail intact.
"""

from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import date, datetime

from briefing import (
    STATUS_CLOSED,
    STATUS_OPEN,
    STATUS_PARTIAL,
    STATUS_REFERRED,
    Briefing,
    Hospital,
    Row,
    ServiceDay,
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
NO_SCHEDULE = "Sem escala"
NO_SCHEDULE_COLOR = "#98A2B3"
NOTE_COLOR = "#B54708"

BRAND = "#1F7A4D"
BRAND_TINT = "#E8F3EC"  # section heading band
LINE = "#B8BFCA"  # row dividers and box borders: visible on white, lighter than text
FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI',Arial,sans-serif"
SNS24 = "808 24 24 24"
DISTANCE_NOTE = "Distâncias em linha reta a partir de casa, não por estrada."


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


def _cell(service: ServiceDay | None) -> tuple[str, str]:
    """(text, colour) for one day of one service."""
    if service is None:
        return NO_SCHEDULE, NO_SCHEDULE_COLOR
    return service.describe(), STATUS_COLOR[service.status]


def _row_notes(row: Row, today: str = "Hoje", tomorrow: str = "Amanhã") -> list[str]:
    return [
        f"{label}: {service.describe_notes()}"
        for label, service in ((today, row.today), (tomorrow, row.tomorrow))
        if service is not None and service.notes
    ]


# ─── Subject ─────────────────────────────────────────────────────────────────


def _count_phrase(counts: dict[str, int]) -> str:
    parts = []
    if counts[STATUS_CLOSED]:
        parts.append(_plural(counts[STATUS_CLOSED], "fechada", "fechadas"))
    if counts[STATUS_PARTIAL]:
        parts.append(f"{counts[STATUS_PARTIAL]} c/ horário reduzido")
    return ", ".join(parts) or "sem restrições"


def build_subject(b: Briefing, update: bool = False) -> str:
    """'🔴 Urgências SNS 28/11 · hoje: 1 fechada · amanhã: 4 c/ horário reduzido'.

    An update between briefings says so right after the date, with its time,
    so it is told apart from the scheduled email in the inbox.
    """
    today = b.counts
    icon = "🔴" if today[STATUS_CLOSED] else "🟠" if today[STATUS_PARTIAL] else "🟢"
    marker = f" · atualização {b.generated_at:%H:%M}" if update else ""
    return (
        f"{icon} Urgências SNS {b.day:%d/%m}{marker} · hoje: {_count_phrase(today)}"
        f" · amanhã: {_count_phrase(b.tomorrow_counts)}"
    )


# ─── HTML ────────────────────────────────────────────────────────────────────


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


def _hospital_html(b: Briefing, hospital: Hospital) -> str:
    label = f"padding:2px 0 4px;font:700 10px/1.2 {FONT};color:#667085;text-transform:uppercase;letter-spacing:.5px;"
    head = f"""
            <tr>
              <td width="30%"></td>
              <td width="35%" style="{label}padding-right:8px;">Hoje · {_e(short_date(b.day))}</td>
              <td width="35%" style="{label}">Amanhã · {_e(short_date(b.tomorrow))}</td>
            </tr>"""

    rows = []
    for row in hospital.rows:
        kind = f'<td valign="top" style="padding:4px 8px 4px 0;{_f(400, 12, "#475467")}">{_e(row.kind)}</td>'
        if row.same:
            text, color = _cell(row.today)
            days = (
                f'<td valign="top" colspan="2" style="padding:4px 0;{_f(600, 12, color)}">{_e(text)} '
                f'<span style="{_f(400, 11, NO_SCHEDULE_COLOR)}">· hoje e amanhã</span></td>'
            )
        else:
            (t_text, t_color), (m_text, m_color) = _cell(row.today), _cell(row.tomorrow)
            days = (
                f'<td valign="top" style="padding:4px 8px 4px 0;{_f(600, 12, t_color)}">{_e(t_text)}</td>'
                f'<td valign="top" style="padding:4px 0;{_f(600, 12, m_color)}">{_e(m_text)}</td>'
            )
        rows.append(f"<tr>{kind}{days}</tr>")
        if notes := _row_notes(row):
            rows.append(
                f'<tr><td></td><td colspan="2" style="padding:0 0 4px;{_f(400, 11, NOTE_COLOR)}">'
                f"⚠ {_e(' · '.join(notes))}</td></tr>"
            )

    region = "" if b.by_distance else hospital.region
    return f"""
        <tr><td style="padding:10px 0;border-bottom:1px solid {LINE};">
          <div style="{_f(600, 14, "#101828", "line-height:1.4;")}">{_e(hospital.name)}</div>
          <div style="{_f(400, 12, "#667085", "padding-bottom:4px;")}">{_meta(hospital.uls, region, km=_km_html(hospital.sample))}</div>
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0">{head}{"".join(rows)}</table>
        </td></tr>"""


def _empty(text: str) -> str:
    return f'<tr><td style="padding:6px 0;{_f(400, 13, "#475467")}">{_e(text)}</td></tr>'


GAP_HINT = "Horas sem serviço escalado contam como fechada."


def _others_title(cfg: Config) -> tuple[str, str]:
    """(title, empty text) for the hospitals section: "Outros" only beside watched ones."""
    if cfg.watch:
        return "Outros hospitais", "Nenhum outro hospital dentro dos filtros."
    return "Hospitais", "Nenhum hospital dentro dos filtros."


def _filter_parts(cfg: Config) -> list[str]:
    parts = []
    if cfg.max_distance_km:
        parts.append(f"Até {cfg.max_distance_km:g} km de casa")
    if cfg.regions:
        parts.append("Regiões: " + ", ".join(cfg.regions))
    if cfg.types:
        parts.append("Tipos: " + ", ".join(cfg.types))
    return parts


def _subtitle(b: Briefing, update: bool = False) -> str:
    stamp = f"dados de {b.updated_at:%d/%m %H:%M}" if b.updated_at else "hora dos dados desconhecida"
    lead = f"Atualização das {b.generated_at:%H:%M} · " if update else ""
    return f"{lead}Hoje e amanhã · {stamp}"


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


def _footer(cfg: Config) -> str:
    distance = f"{DISTANCE_NOTE}<br>" if cfg.home else ""
    return (
        f"<strong>Antes de se deslocar a uma urgência, ligue SNS 24 ({SNS24}).</strong> "
        "Em emergência, 112.<br>"
        f"{distance}"
        f'Fonte: <a href="{_e(cfg.page_url)}" style="color:#667085;">Escalas de Urgências do SNS</a> '
        f"(SPMS). SNS Urgências v{VERSION}."
    )


def build_html(b: Briefing, cfg: Config, update: bool = False) -> str:
    inner = []
    if filters := _filter_parts(cfg):
        inner.append(
            f'<tr><td style="padding:16px 24px 0;{_f(400, 12, "#667085")}">Filtro · {_e(" · ".join(filters))}</td></tr>'
        )
    if b.missing_today:
        inner.append(
            f'<tr><td style="padding:16px 24px 0;{_f(600, 13, "#B42318")}">'
            "O SNS ainda não publicou a escala de hoje.</td></tr>"
        )

    if b.watched:
        inner.append(_section("Os seus hospitais", "".join(_hospital_html(b, h) for h in b.watched), GAP_HINT))
    elif cfg.watch:
        inner.append(_section("Os seus hospitais", _empty(f"Nenhum serviço corresponde a: {', '.join(cfg.watch)}")))

    title, empty = _others_title(cfg)
    hint = "" if b.watched else GAP_HINT  # said once, under the first section
    inner.append(_section(title, "".join(_hospital_html(b, h) for h in b.others) or _empty(empty), hint))

    return _shell(long_date(b.day), _subtitle(b, update), "".join(inner), _footer(cfg))


# ─── Plain text ──────────────────────────────────────────────────────────────


def _hospital_text(hospital: Hospital) -> list[str]:
    km = km_text(hospital.sample)
    lines = [f"  {hospital.name}" + (f" ({km})" if km else "")]
    for row in hospital.rows:
        if row.same:
            lines.append(f"    {row.kind} — hoje e amanhã: {_cell(row.today)[0]}")
        else:
            lines.append(f"    {row.kind} — hoje: {_cell(row.today)[0]} · amanhã: {_cell(row.tomorrow)[0]}")
        lines += [f"      ! {note}" for note in _row_notes(row, "hoje", "amanhã")]
    return lines


def build_text(b: Briefing, cfg: Config, update: bool = False) -> str:
    lines = [f"URGÊNCIAS SNS — {long_date(b.day)}", _subtitle(b, update)]
    if filters := _filter_parts(cfg):
        lines.append("Filtro: " + " · ".join(filters))
    if b.missing_today:
        lines += ["", "! O SNS ainda não publicou a escala de hoje."]

    if b.watched or cfg.watch:
        lines += ["", "OS SEUS HOSPITAIS"]
        for hospital in b.watched:
            lines += _hospital_text(hospital)
        if not b.watched:
            lines.append(f"  Nenhum serviço corresponde a: {', '.join(cfg.watch)}")

    title, empty = _others_title(cfg)
    lines += ["", title.upper()]
    for hospital in b.others:
        lines += _hospital_text(hospital)
    if not b.others:
        lines.append(f"  {empty}")

    lines += ["", f"Antes de se deslocar a uma urgência, ligue SNS 24 ({SNS24}). Em emergência, 112."]
    if cfg.home:
        lines.append(DISTANCE_NOTE)
    lines.append(f"Fonte: {cfg.page_url}")
    return "\n".join(lines)


def build_message(b: Briefing, cfg: Config, update: bool = False) -> Message:
    """The full email. update=True marks one sent between briefings because something changed."""
    return Message(
        subject=build_subject(b, update),
        html_body=build_html(b, cfg, update),
        text_body=build_text(b, cfg, update),
    )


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
