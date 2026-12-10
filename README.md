# SNS Urgências

A daily email briefing of which SNS emergency departments in Portugal are open, running reduced hours, taking INEM referrals only, or closed. The data comes from [Escalas de Urgências do SNS](https://www.sns.gov.pt/servicos-de-urgencia-sns/).

Runs as a Docker service, published to GitHub Container Registry.

---

## What the briefing says

One email at each `SNS_BRIEFING_TIMES` (08:00 by default), covering **today and tomorrow only, grouped by hospital**. Every email lists every hospital inside your filters and every one of its services, open or not. It is a full picture of the two days, not a list of what changed. Each hospital is one block, and each service is one row with a *Hoje* and an *Amanhã* column. When both days read the same, the row says it once, marked *hoje e amanhã*:

```
Hospital Distrital das Caldas da Rainha (18 km)
  Geral — hoje e amanhã: Aberta · 24h
  Ginecológica — hoje: Contacto prévio (SNS 24) · 24h · amanhã: Aberta só 00:00–07:00
  Obstétrica — hoje: Contacto prévio (SNS 24) · 24h · amanhã: Aberta só 00:00–08:00
Hospital Santo André - Leiria (47 km)
  Obstétrica — hoje e amanhã: Só via CODU/INEM · 24h
    ! hoje: Bloco de partos temporariamente sem vagas 00:00–03:00, 03:15–11:15
```

| Section | Contents |
| --- | --- |
| **Os seus hospitais** | The hospitals in `SNS_WATCH`, wherever they are |
| **Outros hospitais** | Every other hospital inside your filters (titled just *Hospitais* when `SNS_WATCH` is empty) |

Remarks such as *Bloco de partos temporariamente sem vagas* sit under the service they belong to, with their hours.

The overview is in the subject, so it is visible in the inbox and in phone notifications:

```
🔴 Urgências SNS 28/11 · hoje: 1 fechada, 1 c/ horário reduzido · amanhã: 4 c/ horário reduzido
```

🔴 means something is closed all day today, 🟠 means reduced hours only, and 🟢 means neither. The counts cover the services inside your filters.

### Updates between briefings

Between briefings the service checks every `SNS_CHECK_MINUTES` (every hour, on the hour, by default) whether the email would now say anything different from the **last email sent**. If something changed, the full email goes out straight away, marked as an update in the subject and header:

```
🔴 Urgências SNS 09/12 · atualização 14:00 · hoje: 2 fechadas · amanhã: 1 c/ horário reduzido
```

That update becomes the new baseline, so each change is sent once rather than every hour until the next briefing. If nothing changed, nothing is sent, and the next email is the scheduled briefing.

With a home set, only changes at the **`SNS_CHECK_NEAREST` hospitals closest to home** (3 by default) trigger an update. These are counted among the hospitals the email lists, so with `SNS_TYPES=Obstétrica,Ginecológica` they are the three nearest maternities. A change anywhere else is logged (*N change(s) at other hospitals, none at the 3 nearest — nothing sent*) and waits for the next briefing. If an update goes out for a nearby change first, the farther change rides along in it, since every email is the full picture. `SNS_CHECK_NEAREST=0`, or no home, makes any hospital count.

A change is any difference in what a service's cell says, including its remarks, or a service appearing or disappearing, on a date both emails cover. Two things do not count:

- **The data timestamp.** SPMS refreshes the dataset about every 40 minutes whether or not anything moved.
- **Midnight.** After it, the last email's *amanhã* is today, and only that shared day is compared. The new *amanhã*, which no email has covered yet, waits for the next briefing.

With no baseline yet (a fresh install, or the first check after upgrading from a version without checks), the first check records the rota as it stands without sending anything. A check that cannot fetch the rota, or cannot send, is logged and simply tried again at the next check. Only the scheduled briefing sends a *resumo indisponível* notice. Updates can go out at any hour, overnight included, because the rota can change at any time.

### Nearest first

Set `HOME_CENTER_LAT` and `HOME_CENTER_LON` and hospitals are sorted by distance from home instead of by region. Each then shows how far away it is, linked to its pin on Google Maps.

Add `SNS_MAX_DISTANCE_KM` to keep only what is within reach. The hospital list and the subject's counts then cover only hospitals inside that radius, while the hospitals in `SNS_WATCH` are always shown however far away they are. Distances are straight-line, not by road, and the email says so.

The rota has no coordinates, so they come from the institution list the [SNS waiting-times portal](https://tempos.min-saude.pt) publishes. The two lists spell names differently (*SUB - Hospital de Pombal* vs *Hospital de Pombal*, *SUB de Moura* vs *Serviço de Urgência Básica de Moura*), so names are compared in a canonical form. A few basic urgencies the portal does not list are built into `locations.py`, geocoded once from OpenStreetMap. Every hospital in the rota currently resolves. A hospital that does not is logged, shown without a distance at the end of each list, and left out when a radius is set. The list is fetched with each briefing and cached on the volume, so an outage at the portal changes nothing.

### How the day is read

The unit is a **service**, meaning one emergency type at one hospital (for example the paediatric ER at Hospital Santa Maria). For each service, the rota lists time slots and their states:

| State in the rota | Treated as |
| --- | --- |
| Aberta | open |
| Aberta / Contacto Prévio SNS 24 | open, call SNS 24 first |
| Aberta / Novo Modelo Projeto Piloto | open |
| Referenciada CODU/INEM | INEM referral only |
| Fechada | closed |

The slots are laid end to end across 00:00–24:00. **Any hour that no slot covers counts as closed.** That is how the rota expresses part-time services: a paediatric ER listed only as `09:00 - 22:00` is closed overnight, even though no slot says *Fechada*. The dashboard leaves those hours out, but the briefing says so.

A service counts once a day, under its worst status: closed all day, then reduced hours. A closed or reduced-hours day reads as what is left (*Aberta só 09:00–24:00*); any other day reads as its timeline (*Contacto prévio (SNS 24) · 24h*), including INEM-referral hours (*Só via CODU/INEM · 24h*). The subject counts only closures and reduced hours.

Hospitals switch from day to day between one combined *Obstétrica e Ginecológica* urgency and two separate ones, each under its own code. Left alone, that would give half-empty rows. Instead, the combined service is paired with each half on the other day, so each row compares like with like. A service with no schedule on one of the days shows *Sem escala* there.

## Where the data comes from

The SNS page contains nothing but a "publish to web" Power BI report. The report is backed by a public dataset that answers plain JSON queries, so the service talks to the same endpoints the embedded report uses instead of scraping a rendered page:

1. it reads the SNS page and takes the report key from the iframe, so a republished report is picked up without a config change (falling back to `SNS_PBI_KEY` if the page cannot be read or its report does not answer);
2. it calls `modelsAndExploration` for the dataset id;
3. it sends one query to `querydata` for every slot at every hospital across the seven days the SNS publishes (today plus six);
4. it decodes Power BI's compressed DSR format into rows.

That is three small requests per briefing, plus one for hospital coordinates when a home is set. SPMS refreshes the dataset roughly every 40 minutes, and the email shows how old the data is.

The project uses only the standard library: no `requirements.txt`, and no `pip install` in the image.

## Silence is never ambiguous

- **SMTP is checked at startup.** The service refuses to start with a broken mail configuration instead of failing at the first briefing a day later.
- **A failed fetch is retried** every 10 minutes for 2 hours. If it still fails, a short ⚠️ *resumo indisponível* email goes out in place of the briefing, so a missing email is never mistaken for a quiet day.
- **Restarts do not lose or duplicate a briefing.** If the container starts after today's briefing time and that briefing was not sent, it is sent right away. If it was already sent, nothing happens.
- **Docker healthcheck.** The idle loop touches `/data/heartbeat` every 15 minutes while it waits, so the container goes unhealthy if the loop stalls, not just because it is between briefings.

## Configuration

All configuration is through environment variables. `docker-compose.yaml` declares every one with its default, and `env.example` has a commented template.

| Variable | Default | |
| --- | --- | --- |
| `SNS_BRIEFING_TIMES` | `08:00` | Comma-separated `HH:MM`; `08:00,20:00` sends two a day |
| `SNS_CHECK_MINUTES` | `60` | Between briefings, check this often for changes and resend if any; `0` turns checks off, minimum `10` |
| `SNS_CHECK_NEAREST` | `3` | Only changes at this many hospitals closest to home trigger an update; `0` means any. Needs `HOME_CENTER_*` |
| `SNS_TIMEZONE` | `Europe/Lisbon` | |
| `SNS_RUN_ON_START` | `false` | `true` sends one briefing immediately on every start |
| `SNS_WATCH` | | Hospitals to follow, matched as accent- and case-insensitive substrings of the hospital or ULS name |
| `SNS_REGIONS` | all | `Norte`, `Centro`, `Lisboa`, `Alentejo`, `Algarve` |
| `SNS_TYPES` | all | `Geral`, `Pediátrica`, `Obstétrica`, `Ginecológica`, `Básica` |
| `HOME_CENTER_LAT`, `HOME_CENTER_LON` | | Decimal degrees (longitude is negative in Portugal). Sorts hospitals nearest first and shows distances |
| `SNS_MAX_DISTANCE_KM` | `0` | Keep only services within this radius of home; `0` means no limit |
| `EMAIL_TO` | | Required. Comma-separated, sent as Bcc |
| `EMAIL_FROM` | `SMTP_USERNAME` | |
| `SMTP_HOST` | | Required unless `SNS_DRY_RUN=true` |
| `SMTP_PORT` | `587` | `465` when `SMTP_SSL=true` |
| `SMTP_USERNAME`, `SMTP_PASSWORD` | | |
| `SMTP_STARTTLS`, `SMTP_SSL` | `true`, `false` | |
| `SNS_STATE_DIR` | `/data` | Must be the mounted volume |
| `SNS_DRY_RUN` | `false` | Render and log without sending |
| `LOG_LEVEL` | `INFO` | |

`SNS_WATCH` matches substrings of both hospital and ULS names, so be specific. `Leiria` brings in the whole of *ULS Região de Leiria*, including Alcobaça and Pombal. `Santa Maria` also matches *Santa Maria Maior* (Barcelos) and *Santa Maria da Feira*, while `Hospital Santa Maria` matches only the Lisbon hospital. `SNS_REGIONS`, `SNS_TYPES` and `SNS_MAX_DISTANCE_KM` decide which other hospitals are listed and counted; watched hospitals are always shown. With none of them set, every email lists the whole country, about 90 hospitals.

A typical local setup:

```
SNS_WATCH=Caldas,Leiria,Santarém
HOME_CENTER_LAT=…
HOME_CENTER_LON=…
SNS_MAX_DISTANCE_KM=60
```

## Running it

### Docker

Deploy `docker-compose.yaml` as a stack, with the environment filled in from `env.example`.

The volume holds the last briefing slot sent, which the restart logic relies on, and what the last email said, which the hourly check compares against. It also keeps the last email sent as `last_briefing.html` and `.txt`, so you can look at one without waiting for the mail, and the cached hospital coordinates as `institutions.json`.

To send a briefing now, outside the schedule:

```bash
docker exec snsurgencias python3 SNSUrgencias.py --once
```

To run one change check now, which sends an update only if something changed since the last email:

```bash
docker exec snsurgencias python3 SNSUrgencias.py --check
```

### Locally

```bash
cp env.example .env               # set SNS_STATE_DIR=./data
python3 SNSUrgencias.py --preview # fetch and render only: prints the text, writes data/last_briefing.html
python3 SNSUrgencias.py --once    # send one briefing and exit
python3 SNSUrgencias.py --check   # one change check: send an update only if something changed
python3 SNSUrgencias.py           # run the scheduler
python3 -m unittest -v            # offline tests
```

`--preview` needs no SMTP settings and changes no state.

## Project layout

| File | |
| --- | --- |
| `SNSUrgencias.py` | Entry point: scheduler, change checks, retries, `--once` / `--check` / `--preview` |
| `sns.py` | Power BI discovery, query and DSR decoding |
| `briefing.py` | Slots to services, then hospitals: gaps, statuses, today/tomorrow rows, split-service pairing, filters, change fingerprint |
| `locations.py` | Hospital coordinates: portal list, name matching, built-in fallbacks |
| `render.py` | Subject, HTML and text bodies, and the failure notice |
| `mailer.py` | SMTP delivery |
| `state.py` | Persisted state (last slot, last email's fingerprint), preview files, heartbeat |
| `config.py` | Environment parsing and validation |

## Disclaimer

This tool only relays the published rota. It is not medical advice and is not a source for deciding where to go in an emergency. **Before going to an emergency department, call SNS 24 (808 24 24 24). In an emergency, call 112.**
