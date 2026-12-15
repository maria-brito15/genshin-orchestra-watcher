"""Pull performances (date, place, tickets) out of documents.

Two routes:
* schema.org Event data, when the page has it;
* text: every future date is paired with the city of its block.

Nothing is inferred beyond that. A field that is not clearly present stays
None, and a date with neither a city nor a venue is not reported at all.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from .config import City
from .http import is_web_url
from .models import INFO_FIELDS, Document, TicketStatus
from .relevance import is_genshin_concert

# ------------------------------------------------------------------ dates

_MONTHS = {
    1: "january jan januar janvier janv enero ene janeiro",
    2: "february feb februar février fevrier févr febrero fevereiro fev",
    3: "march mar märz maerz mars marzo março marco",
    4: "april apr avril avr abril abr",
    5: "may mai mayo maio",
    6: "june jun juni juin junio junho",
    7: "july jul juli juillet juil julio julho",
    8: "august aug août aout agosto ago",
    9: "september sep sept septembre septiembre setembro set",
    10: "october oct oktober okt octobre octubre outubro out",
    11: "november nov novembre noviembre novembro",
    12: "december dec dezember dez décembre decembre déc diciembre dic dezembro",
}
_MONTH_OF = {name: number for number, names in _MONTHS.items() for name in names.split()}
_M = "(" + "|".join(sorted(_MONTH_OF, key=len, reverse=True)) + r")\.?"
_ORD = r"(?:\s*(?:st|nd|rd|th|er|º|\.))?"
_DASH = r"\s*(?:[–—~～-]|to|and|&|,|bis|und|et|au|y|al|e|a)\s*"
_WEEKDAY = r"(?:\s*[（(][^()（）]{1,6}[)）])?"

_DATE_PATTERNS = [
    # October 2 – October 3, 2023 / September 28 – 29, 2024 / Jan 9th, 2027
    ("mdy", re.compile(
        rf"\b{_M}\s+(\d{{1,2}}){_ORD}(?:{_DASH}(?:{_M}\s+)?(\d{{1,2}}){_ORD})?,?\s+(20\d\d)\b", re.I)),
    # 2nd DEC 2024 / 28.–29. September 2024 / 8 de diciembre de 2024
    ("dmy", re.compile(
        rf"\b(\d{{1,2}}){_ORD}(?:{_DASH}(\d{{1,2}}){_ORD})?\s+(?:de\s+)?{_M},?\s+(?:de\s+)?(20\d\d)\b", re.I)),
    # 2024年9月5日(木) , 6日(金) / 2024년 11월 23일
    ("cjk", re.compile(
        rf"(20\d\d)\s*[年년]\s*(\d{{1,2}})\s*[月월]\s*(\d{{1,2}})\s*[日号號일]{_WEEKDAY}"
        rf"(?:\s*[,、・~～–-]\s*(?:(\d{{1,2}})\s*[月월]\s*)?(\d{{1,2}})\s*[日号號일])?")),
    # 2027-01-09 / 2027.1.9 / 2027/01/09
    ("ymd", re.compile(r"(?<![\d./-])(20\d\d)([./-])(\d{1,2})\2(\d{1,2})(?![\d/-])")),
]

_SALE = re.compile(
    r"ticket sales?|on[- ]sale|presale|pre-sale|sales? (?:start|open|begin)|tickets? (?:available|release)"
    r"|発売|先行|受付|販売|开售|開售|预售|預售|售票|开票|抢票|판매|예매|오픈|vorverkauf|verkaufsstart|mise en vente"
    r"|prévente|en vente|venta|preventa|vendas?|pré-venda",
    re.I,
)
_PRESALE = re.compile(
    r"presale|pre-sale|先行|预售|預售|선예매|prévente|preventa|pré-venda|member|early access|fan ?club", re.I
)


@dataclass(frozen=True)
class DateHit:
    start: date
    end: date | None
    pos: int
    stop: int
    sale: bool
    presale: bool


def _make(year: str, month: int, day: str) -> date | None:
    try:
        return date(int(year), month, int(day))
    except ValueError:
        return None


def find_dates(text: str) -> list[DateHit]:
    hits: list[DateHit] = []
    for kind, pattern in _DATE_PATTERNS:
        for m in pattern.finditer(text):
            first = last = None
            if kind == "mdy":
                month = _MONTH_OF[m[1].lower()]
                first = _make(m[5], month, m[2])
                if m[4]:
                    last_month = _MONTH_OF[m[3].lower()] if m[3] else month
                    last = _make(m[5], last_month, m[4])
                    if first and last and first > last and m[3]:  # December 30 – January 2, 2025
                        first = _make(str(int(m[5]) - 1), month, m[2])
            elif kind == "dmy":
                month = _MONTH_OF[m[3].lower()]
                first = _make(m[4], month, m[1])
                last = _make(m[4], month, m[2]) if m[2] else None
            elif kind == "cjk":
                first = _make(m[1], int(m[2]), m[3])
                last = _make(m[1], int(m[4] or m[2]), m[5]) if m[5] else None
            else:
                first = _make(m[1], int(m[3]), m[4])
            if not first:
                continue
            if last and not timedelta(0) < last - first <= timedelta(days=31):
                last = None
            before = _same_item(text, m.start())
            hits.append(DateHit(
                first, last, m.start(), m.end(), bool(_SALE.search(before)), bool(_PRESALE.search(before))
            ))
    hits.sort(key=lambda h: (h.pos, -h.stop))
    clean: list[DateHit] = []
    for hit in hits:
        if not clean or hit.pos >= clean[-1].stop:
            clean.append(hit)
    return clean


def _same_item(text: str, pos: int) -> str:
    """The current line up to `pos`, plus the line above it (usually a label)."""
    lines = text[max(0, pos - 160):pos].split("\n")
    current = lines.pop()
    while lines and not lines[-1].strip():
        lines.pop()
    above = lines[-1] if lines and not current.strip() else ""
    return f"{above[-60:]} {current[-80:]}"


# ----------------------------------------------------------------- places


class Gazetteer:
    """Recognises city names in running text."""

    def __init__(self, cities: list[City]) -> None:
        self._by_name: dict[str, City] = {}
        latin, other = [], []
        for city in cities:
            for name in (city.name, *city.aliases):
                if re.search(r"[A-Za-z]", name):
                    for form in {name, name.upper()}:
                        self._by_name.setdefault(form, city)
                        latin.append(re.escape(form))
                else:
                    self._by_name.setdefault(name, city)
                    other.append(re.escape(name))
        by_length = lambda items: "|".join(sorted(set(items), key=len, reverse=True))  # noqa: E731
        # Japanese 京都 must not match inside 東京都, hence the look-behind.
        self._pattern = re.compile(rf"(?<!\w)(?:{by_length(latin)})(?!\w)|(?<!東)(?<!东)(?:{by_length(other)})")

    def find(self, text: str) -> list[tuple[int, City]]:
        return [(m.start(), self._by_name[m.group()]) for m in self._pattern.finditer(text)]

    def lookup(self, text: str) -> City | None:
        found = self.find(text)
        return found[0][1] if found else None


_VENUE_WORD = re.compile(
    r"\b(?:arena|hall|theat(?:er|re)s?|théâtre|teatro|auditori(?:um|o)|opera|opéra|oper|centre|center|centro"
    r"|stadium|apollo|zénith|zenith|philharmonic\w*|philharmoni\w*|filharmonik|musikverein|konzerthaus|halle"
    r"|coliseum|palace|palais|palacio|pavilion|expo|esplanade|roundhouse|amphitheat\w+|grand cube|conservatory"
    r"|pacifico|playhouse|garden|dome|museum|concertgebouw|tempodrom|carnegie|auditorio|sala)\b"
    r"|ホール|劇場|会館|アリーナ|オーチャード|パシフィコ|グランキューブ|フォーラム|剧院|音乐厅|大剧院|体育馆|體育館|音樂廳"
    r"|大劇院|演艺中心|藝術中心|艺术中心|文化中心|会议中心|극장|아트홀|콘서트홀|예술의전당|평화의전당|체육관|아레나|센터|음악당",
    re.I,
)
_VENUE_LABEL = re.compile(
    r"(?:^|\n)\s*(?:venue|location|lieu|ort|veranstaltungsort|lugar|recinto|local|会場|會場|地点|地點|场馆|場館|장소|공연장)"
    r"\s*[:：]?\s*\n?\s*([^\n]{3,90})",
    re.I,
)
_TIME = re.compile(
    r"(?<![\d:.])([01]?\d|2[0-3])[:h]([0-5]\d)(?!\d)(?::[0-5]\d)?\s*([ap]\.?m\b\.?)?"
    r"|\b(1[0-2]|0?[1-9])\s*([ap]\.?m\b)",
    re.I,
)
_DOORS = re.compile(r"doors?|開場|入場|einlass|ouverture des portes|apertura|입장|入场", re.I)


def find_venue(block: str) -> str | None:
    for m in _VENUE_LABEL.finditer(block):
        value = m[1].strip(" :：-–")
        if value.startswith("（") and value.endswith("）"):
            value = value[1:-1]
        if not _TIME.search(value) and not find_dates(value):
            return value
    for raw in block.split("\n"):
        line = raw.strip(" ,·•-–|")
        if line.startswith("（") and line.endswith("）"):
            line = line[1:-1]
        if not 4 <= len(line) <= 80 or not _VENUE_WORD.search(line):
            continue
        if not re.search(r"https?:|[.!?。！？]\s*$|[:：]|ticket|チケット|concert tour|©|^・|\d/\d", line, re.I):
            return line
    return None


def find_times(block: str) -> list[str]:
    """Performance start times as HH:MM, ignoring door times."""
    times: list[str] = []
    for m in _TIME.finditer(block):
        line_start = block.rfind("\n", 0, m.start()) + 1
        line_end = block.find("\n", m.end())
        line = block[line_start:line_end if line_end >= 0 else len(block)]
        if re.search(r"business hours|office hours|monday|mon\b.*fri\b|营业时间|営業時間|受付時間", line, re.I):
            continue
        around = block[max(line_start, m.start() - 14):m.start()] + " " + \
            block[m.end():m.end() + 6 if line_end < 0 else min(line_end, m.end() + 6)]
        if _DOORS.search(around) and not re.search(r"開演|start|beginn|공연", around, re.I):
            continue
        if _SALE.search(_same_item(block, m.start())):
            continue
        # Times that follow a timezone note on a sale line, e.g. "12:00 CET".
        if re.match(r"\s*\(?(?:CES?T|BST|GMT|UTC|[JKM]ST|SGT|MYT|E[SD]T|P[SD]T)", block[m.end():m.end() + 7]) \
                and _SALE.search(block[max(0, m.start() - 60):m.start()]):
            continue
        hour, minute = (int(m[1]), m[2]) if m[1] else (int(m[4]), "00")
        meridiem = (m[3] or m[5] or "").lower()
        if meridiem.startswith("p") and hour < 12:
            hour += 12
        elif meridiem.startswith("a") and hour == 12:
            hour = 0
        times.append(f"{hour:02d}:{minute}")
    return list(dict.fromkeys(times))[:4]


# ---------------------------------------------------------------- tickets

_SYMBOLS = {
    "US$": "USD", "S$": "SGD", "HK$": "HKD", "NT$": "TWD", "R$": "BRL", "C$": "CAD", "CA$": "CAD", "A$": "AUD",
    "MX$": "MXN", "€": "EUR", "£": "GBP", "₩": "KRW", "RM": "MYR", "฿": "THB", "₱": "PHP", "Rp": "IDR",
    "円": "JPY", "원": "KRW", "CHF": "CHF",
}
_CODES = [
    "USD", "EUR", "GBP", "JPY", "KRW", "SGD", "MYR", "THB", "IDR", "MXN", "CAD", "AUD",
    "CNY", "RMB", "HKD", "TWD", "BRL", "CHF", "PHP", "VND", "AED", "NZD",
]
_DOLLAR = {"US": "USD", "CA": "CAD", "MX": "MXN", "SG": "SGD", "AU": "AUD", "NZ": "NZD", "HK": "HKD", "TW": "TWD"}
_YEN = {"JP": "JPY", "CN": "CNY"}
_NUM = r"\d{1,3}(?:[.,'’ ]\d{3})+(?:[.,]\d{2})?|\d+(?:[.,]\d{2})?"
_SYM = "|".join(re.escape(s) for s in sorted([*_SYMBOLS, *_CODES, "$", "¥", "￥"], key=len, reverse=True))
_PRICE = re.compile(
    rf"(?<![\w$])({_SYM})\s*({_NUM})(?:\s*[-–~～]\s*(?:{_SYM})?\s*({_NUM}))?(?![\d%])"
    rf"|(?<![\d.,:])({_NUM})\s*(?:{_SYM})?(?:\s*[-–~～]\s*({_NUM}))?\s*({_SYM})(?!\w)")


def _amount(raw: str) -> float | None:
    digits = re.sub(r"['’ ]", "", raw)
    if re.search(r"[.,]\d{2}$", digits) and not re.search(r"^\d{1,3}[.,]\d{3}$", digits):
        digits = re.sub(r"[.,]", "", digits[:-3]) + "." + digits[-2:]
    else:
        digits = re.sub(r"[.,]", "", digits)
    try:
        return float(digits)
    except ValueError:
        return None


def find_prices(block: str, country_code: str | None) -> list[dict]:
    """Prices with currency. Ambiguous symbols are resolved by country or dropped."""
    prices: list[dict] = []
    for m in _PRICE.finditer(block):
        symbol = m[1] or m[6]
        low, high = _amount(m[2] or m[4]), _amount(m[3] or m[5]) if (m[3] or m[5]) else None
        if symbol == "$":
            currency = _DOLLAR.get(country_code or "")
        elif symbol in ("¥", "￥"):
            currency = _YEN.get(country_code or "")
        else:
            currency = _SYMBOLS.get(symbol, "CNY" if symbol == "RMB" else symbol)
        if not currency or low is None or low <= 0:
            continue
        line_start = block.rfind("\n", 0, m.start()) + 1
        label = block[line_start:m.start()].strip(" :：-–•")
        if not label:
            above = [ln.strip() for ln in block[:line_start].split("\n") if ln.strip()]
            label = above[-1] if above else ""
        ok_label = 0 < len(label) <= 30 and not re.search(r"\d{3}|https?:", label) and not _PRICE.search(label)
        entry = {"category": label.rstrip(" :：") if ok_label else None, "min": low, "max": high, "currency": currency}
        if entry not in prices:
            prices.append(entry)
    return prices[:12]


_SOLD_OUT = re.compile(
    r"sold[- ]?out|ausverkauft|complet\b|agotad[oa]s?|esgotad[oa]s?|完売|売り切れ|售罄|售完|매진", re.I)
_ON_SALE = re.compile(
    r"(?:now )?on sale(?: now)?\b(?! (?:from|on|at|in|soon|date|start))"
    r"|tickets (?:are )?available now|buy now|jetzt erhältlich"
    r"|発売中|販売中|热售|熱賣|熱售|售票中|판매 ?중|예매 ?중", re.I)
_SOON = re.compile(
    r"coming soon|to be announced|\btba\b|stay tuned|近日|coming up|敬请期待|敬請期待|즉시 공개|추후 공개|demnächst"
    r"|prochainement|próximamente|em breve", re.I)
_PAUSED = re.compile(r"currently unavailable|sales? (?:paused|suspended)|off[- ]sale|販売終了|受付終了|판매 ?종료", re.I)
_TICKET_LINK = re.compile(
    r"ticket|buy|book|purchase|チケット|購入|予約|购票|購票|门票|門票|예매|티켓|karten|billet|entradas|ingressos|boletos", re.I)
_TICKET_WORD = re.compile(_SALE.pattern + r"|tickets?\b|チケット|门票|門票|티켓", re.I)
_CANCELLED = re.compile(
    r"(?:has been|have been|is|was) (?:cancelled|canceled)|公演中止|开催中止|演出取消|wurde abgesagt|a été annulé", re.I)


def ticket_status(block: str, sale: date | None, today: date) -> str | None:
    if _SOLD_OUT.search(block):
        return TicketStatus.SOLD_OUT
    if _PAUSED.search(block):
        return TicketStatus.UNAVAILABLE
    if sale and sale > today:
        return TicketStatus.NOT_YET
    if _ON_SALE.search(block):
        return TicketStatus.AVAILABLE
    if any(_TICKET_WORD.search(block[max(0, m.start() - 60):m.end() + 20]) for m in _SOON.finditer(block)):
        return TicketStatus.NOT_YET
    if sale:
        return TicketStatus.UNVERIFIED  # sales opened, current availability unknown
    return None


# ------------------------------------------------------------- performances


def blank_info() -> dict:
    return dict.fromkeys(INFO_FIELDS)


def extract_performances(doc: Document, gazetteer: Gazetteer, today: date, *, use_text: bool = True) -> list[dict]:
    """Upcoming performances on a page, one `info` dict each.

    `use_text=False` restricts the search to structured data. It is used for
    ticket shops, where unrelated shows share the page with the concert.
    """
    found = _from_jsonld(doc, gazetteer, today)
    if use_text:
        for info in _from_text(doc, gazetteer, today):
            twin = next((f for f in found if f["date"] == info["date"] and _same_place(f, info)), None)
            if twin is None:
                found.append(info)
            else:
                for key, value in info.items():
                    if twin[key] in (None, []) and value:
                        twin[key] = value
    return found


def _same_place(a: dict, b: dict) -> bool:
    return not (a["city"] and b["city"]) or a["city"] == b["city"]


def _from_text(doc: Document, gazetteer: Gazetteer, today: date) -> list[dict]:
    text = doc.text
    dates = find_dates(text)
    shows = [d for d in dates if not d.sale]
    if not any((d.end or d.start) >= today for d in shows):
        return []
    cities = gazetteer.find(text)
    blocks = _assign_blocks(text, shows, cities)

    results: dict[tuple, dict] = {}
    for hit, city, start, stop in blocks:
        if (hit.end or hit.start) < today:
            continue
        block = text[start:stop]
        venue = find_venue(block)
        info = blank_info()
        info.update(
            date=hit.start.isoformat(),
            end_date=hit.end.isoformat() if hit.end else None,
            venue=venue,
            start_times=find_times(text[hit.stop:min(stop, hit.stop + 250)]) or None,
            mode="in_person",
        )
        if city:
            info.update(city=city.name, country=city.country, country_code=city.code, timezone=city.timezone)
        info["prices"] = find_prices(block, info["country_code"]) or None
        sales = [d for d in dates if d.sale and start <= d.pos < stop]
        general = next((d for d in sales if not d.presale), None)
        early = next((d for d in sales if d.presale), None)
        if general:
            info["sale_date"] = general.start.isoformat()
            tail = text[general.stop:general.stop + 40].split("\n")
            note = next((t.strip(" |,()（）") for t in tail if _TIME.search(t)), None)
            info["sale_note"] = note
        if early:
            info["presale_date"] = early.start.isoformat()
        info["ticket_status"] = ticket_status(text[start:min(stop, hit.stop + 600)], general.start if general else None, today)
        if _CANCELLED.search(block):
            info["event_status"] = "cancelled"
        link = next((ln for ln in doc.links if start <= ln.offset < stop and _TICKET_LINK.search(ln.text)), None)
        if link:
            info["ticket_url"] = link.url
        key = (info["date"], info["city"])
        if key in results:
            for name, value in info.items():
                if results[key][name] in (None, []) and value:
                    results[key][name] = value
        else:
            results[key] = info
    rows = list(results.values())
    _share_venues(rows)
    # A date without a venue is usually something else: a news date, the old
    # date of a moved show, the start of ticket sales. Better to miss it here
    # (the announcement itself still triggers an alert) than to invent a show.
    rows = [r for r in rows if r["venue"] and r["city"] or r["venue"] and _is_labelled(text, r["venue"])]
    # The same date listed once with and once without a city is one show.
    with_city = {r["date"] for r in rows if r["city"]}
    rows = [r for r in rows if r["city"] or r["date"] not in with_city]
    _share_prices(text, blocks, rows)
    return rows


def _share_venues(rows: list[dict]) -> None:
    """Consecutive nights in one city usually print the venue only once."""
    for row in rows:
        if row["venue"] or not row["city"]:
            continue
        day = date.fromisoformat(row["date"])
        for other in rows:
            near = abs(date.fromisoformat(other["date"]) - day) <= timedelta(days=2)
            if near and other["city"] == row["city"] and other["venue"]:
                row["venue"] = other["venue"]
                break


def _is_labelled(text: str, venue: str) -> bool:
    """The page itself calls this text the venue ("Venue: ...")."""
    return any(venue in m[1] for m in _VENUE_LABEL.finditer(text))


def _assign_blocks(
    text: str, shows: list[DateHit], cities: list[tuple[int, City]]
) -> list[tuple[DateHit, City | None, int, int]]:
    """Pair every date with a city and a text range.

    Pages list either "city, date, venue" or "date, venue, city". Both
    readings are tried and the one that explains more dates (then the one with
    the shorter distances) is used for the entire page.
    """

    def nearest(before: bool) -> list[tuple[int, City] | None]:
        picks: list[tuple[int, City] | None] = []
        for i, hit in enumerate(shows):
            low = shows[i - 1].stop if i else 0
            high = shows[i + 1].pos if i + 1 < len(shows) else len(text)
            if before:
                inside = [c for c in cities if max(low, hit.pos - 400) <= c[0] < hit.pos]
                picks.append(inside[-1] if inside else None)
            else:
                inside = [c for c in cities if hit.stop <= c[0] < min(high, hit.stop + 400)]
                picks.append(inside[0] if inside else None)
        return picks

    def cost(picks: list[tuple[int, City] | None]) -> tuple[int, int]:
        distance = sum(abs(p[0] - h.pos) for p, h in zip(picks, shows, strict=True) if p)
        return (sum(p is None for p in picks), distance)

    ahead, behind = nearest(True), nearest(False)
    city_first = cost(ahead) <= cost(behind)
    picks = ahead if city_first else behind

    # "Osaka: Sept 28 18:00 / Sept 29 13:30" - the second date has no city of
    # its own and belongs to its neighbour.
    direct = {hit.start for hit, pick in zip(shows, picks, strict=True) if pick}
    order = range(1, len(shows)) if city_first else range(len(shows) - 2, -1, -1)
    for i in order:
        other = i - 1 if city_first else i + 1
        gap = shows[i].pos - shows[other].stop if city_first else shows[other].pos - shows[i].stop
        if picks[i] is None and picks[other] is not None and gap < 80 and shows[i].start not in direct:
            picks[i] = picks[other]

    blocks = []
    for i, hit in enumerate(shows):
        pick = picks[i]
        if city_first:
            start = pick[0] if pick else hit.pos
            later = [p[0] for p in picks[i + 1:] if p and p is not pick and p[0] > hit.pos]
            stop = later[0] if later else len(text)
            if not pick and i + 1 < len(shows):
                stop = min(stop, shows[i + 1].pos)
        else:
            start = hit.pos
            stop = shows[i + 1].pos if i + 1 < len(shows) else len(text)
        blocks.append((hit, pick[1] if pick else None, start, min(stop, hit.stop + 900)))
    return blocks


def _share_prices(text: str, blocks: list, rows: list[dict]) -> None:
    """Apply one price table to all shows when the page has a single one.

    Only within one country: tours are priced per market.
    """
    if not rows or len({r["country_code"] for r in rows}) != 1 or not rows[0]["country_code"]:
        return
    last_show = max(hit.stop for hit, *_ in blocks)
    first_show = min(hit.pos for hit, *_ in blocks)
    between = find_prices(text[first_show:last_show], rows[0]["country_code"])
    after = find_prices(text[last_show:last_show + 2500], rows[0]["country_code"])
    if after and not between:
        for row in rows:
            row["prices"] = after


# ---------------------------------------------------------- structured data

_AVAILABILITY = {
    "instock": TicketStatus.AVAILABLE, "onlineonly": TicketStatus.AVAILABLE,
    "limitedavailability": TicketStatus.AVAILABLE, "presale": TicketStatus.AVAILABLE,
    "preorder": TicketStatus.NOT_YET, "outofstock": TicketStatus.UNAVAILABLE,
    "discontinued": TicketStatus.UNAVAILABLE, "soldout": TicketStatus.SOLD_OUT,
}


def _text(value: object) -> str | None:
    if isinstance(value, list):
        names = [n for n in (_text(v) for v in value) if n]
        return ", ".join(dict.fromkeys(names)) or None
    if isinstance(value, dict):
        value = value.get("name")
    if not isinstance(value, (str, int, float)):
        return None
    return " ".join(str(value).split())[:300] or None


def _moment(value: object) -> tuple[date | None, str | None, str | None]:
    """(date, HH:MM, raw ISO string when it carries an offset) from ISO 8601."""
    if not isinstance(value, str):
        return None, None, None
    raw = value.strip()
    try:
        if len(raw) <= 10:
            return date.fromisoformat(raw), None, None
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return None, None, None
    return moment.date(), moment.strftime("%H:%M"), raw if moment.tzinfo else None


def _web(value: object) -> str | None:
    return value if isinstance(value, str) and is_web_url(value) else None


def _from_jsonld(doc: Document, gazetteer: Gazetteer, today: date) -> list[dict]:
    results = []
    for node in doc.jsonld:
        name = _text(node.get("name")) or ""
        if not (is_genshin_concert(name) or is_genshin_concert(f"{name} {doc.title}") and len(doc.jsonld) == 1):
            continue
        start, clock, aware = _moment(node.get("startDate"))
        end, _, _ = _moment(node.get("endDate"))
        if not start or (end or start) < today:
            continue
        info = blank_info()
        place = node.get("location")
        place = place[0] if isinstance(place, list) and place else place
        place = place if isinstance(place, dict) else {"name": place}
        address = place.get("address")
        parts = address if isinstance(address, dict) else {"streetAddress": address}
        locality, country = _text(parts.get("addressLocality")), _text(parts.get("addressCountry"))
        where = " ".join(p for p in (locality, _text(place.get("name")), _text(parts.get("streetAddress"))) if p)
        city = gazetteer.lookup(locality or "") or gazetteer.lookup(where)
        if city:
            info.update(city=city.name, country=city.country, country_code=city.code, timezone=city.timezone)
        else:
            info.update(city=locality, country=country)
        if aware and city:  # show local time even when the page gives UTC
            local = datetime.fromisoformat(aware).astimezone(ZoneInfo(city.timezone))
            start, clock = local.date(), local.strftime("%H:%M")
        pieces = [_text(parts.get(k)) for k in
                  ("streetAddress", "postalCode", "addressLocality", "addressRegion", "addressCountry")]
        online = "VirtualLocation" in str(place.get("@type")) or "Online" in str(node.get("eventAttendanceMode"))
        info.update(
            date=start.isoformat(),
            end_date=end.isoformat() if end and end > start else None,
            # Midnight almost always means "no time given".
            start_times=[clock] if clock and clock != "00:00" else None,
            region=_text(parts.get("addressRegion")),
            venue=_text(place.get("name")),
            address=", ".join(dict.fromkeys(p for p in pieces if p)) if parts.get("streetAddress") else None,
            venue_url=_web(place.get("url")) or _web(place.get("sameAs")),
            organizer=_text(node.get("organizer")),
            performers=_text(node.get("performer")),
            mode="online" if online else "in_person",
        )
        organizer = node.get("organizer")
        if isinstance(organizer, dict):
            info["organizer_url"] = _web(organizer.get("url"))
        status = str(node.get("eventStatus") or "").rsplit("/", 1)[-1].lower()
        info["event_status"] = {
            "eventcancelled": "cancelled", "eventpostponed": "postponed", "eventrescheduled": "rescheduled",
        }.get(status)
        _offers(node.get("offers"), info, today)
        if not (info["city"] or info["venue"]):
            continue
        results.append(info)
    return _merge_same_day(results)


def _offers(raw: object, info: dict, today: date) -> None:
    offers = [o for o in (raw if isinstance(raw, list) else [raw]) if isinstance(o, dict)]
    prices, states, opens = [], [], []
    for offer in offers:
        low = offer.get("lowPrice", offer.get("price"))
        currency = offer.get("priceCurrency")
        try:
            value = float(str(low).replace(",", "")) if low not in (None, "") else None
            high = float(str(offer["highPrice"]).replace(",", "")) if offer.get("highPrice") else None
        except ValueError:
            value = high = None
        if value and isinstance(currency, str) and re.fullmatch(r"[A-Z]{3}", currency):
            entry = {"category": _text(offer.get("name")), "min": value, "max": high, "currency": currency}
            if entry not in prices:
                prices.append(entry)
        state = _AVAILABILITY.get(str(offer.get("availability") or "").rsplit("/", 1)[-1].lower())
        if state:
            states.append(state)
        opening = _moment(offer.get("validFrom"))[0]
        if opening:
            opens.append(opening)
        info["ticket_url"] = info["ticket_url"] or _web(offer.get("url"))
        info["ticket_provider"] = info["ticket_provider"] or _text(offer.get("seller"))
    info["prices"] = prices[:12] or None
    if opens:
        info["sale_date"] = min(opens).isoformat()
    if opens and min(opens) > today:
        info["ticket_status"] = TicketStatus.NOT_YET
    elif states:
        ranking = [TicketStatus.AVAILABLE, TicketStatus.NOT_YET, TicketStatus.UNAVAILABLE, TicketStatus.SOLD_OUT]
        info["ticket_status"] = min(states, key=ranking.index)


def _merge_same_day(rows: list[dict]) -> list[dict]:
    """A matinee and an evening show on one day become one record with two times."""
    merged: dict[tuple, dict] = {}
    for row in rows:
        key = (row["date"], row["city"] or row["venue"])
        if key not in merged:
            merged[key] = row
            continue
        kept = merged[key]
        times = sorted({*(kept["start_times"] or []), *(row["start_times"] or [])})
        for name, value in row.items():
            if kept[name] in (None, []):
                kept[name] = value
        kept["start_times"] = times or None
    return list(merged.values())


@lru_cache(maxsize=1)
def ticket_hosts() -> tuple[str, ...]:
    """Well-known box offices, used only to label links, never to grant trust."""
    return (
        "ticketmaster.", "eventim.", "axs.com", "livenation.", "sistic.com", "ticketek.", "ticketlink.co.kr",
        "interpark.com", "yes24.com", "eplus.jp", "l-tike.com", "pia.jp", "ticketmelon.com", "thaiticketmajor.com",
        "damai.cn", "maoyan.com", "showstart.com", "kktix.com", "tixcraft.com", "cityline.com", "hkticketing.com",
        "cloudjoi.com", "ticket2u.com", "bookmyshow.com", "fnacspectacles.com", "seetickets.", "dice.fm",
        "loket.com", "tiket.com", "sympla.com.br", "eventbrite.", "superboletos.com", "ticketcharge.com",
    )
