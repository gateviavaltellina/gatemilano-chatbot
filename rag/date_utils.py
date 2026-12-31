from __future__ import annotations
import re
from datetime import datetime, timezone, timedelta, date as _date
from zoneinfo import ZoneInfo

_ROME = ZoneInfo("Europe/Rome")

# Le serate vanno fino alle 05:00: tra mezzanotte e le 06:00 la notte del club è
# ancora quella iniziata la sera prima. Per date/eventi consideriamo quindi il
# "giorno di servizio", che ruota alle 06:00 e non a mezzanotte.
CLUB_NIGHT_ROLLOVER_HOUR = 6


def business_now(now: datetime | None = None) -> datetime:
    """Ora 'di servizio': prima delle 06:00 restituisce il giorno precedente,
    così la serata ancora in corso (es. iniziata alle 23 di ieri) conta come oggi."""
    now = now or datetime.now(_ROME)
    return now - timedelta(hours=CLUB_NIGHT_ROLLOVER_HOUR)


def format_current_datetime(now: datetime | None = None) -> str:
    """Stringa "DATA E ORA ATTUALE" per il prompt. Dopo mezzanotte e prima delle 06:00
    aggiunge la NOTTE CLUB IN CORSO (= la serata di ieri sera, ancora quella corrente):
    senza questo il bot, vedendo l'orologio già al giorno dopo, tratta l'evento di
    stanotte come "già passato" (caso reale: alle 00:08 diceva che il Perreo del sabato
    era finito, mentre si va avanti fino alle 03:00)."""
    now = now or datetime.now(_ROME)
    s = now.strftime("%A %-d %B %Y, %H:%M (Europe/Rome)")
    if now.hour < CLUB_NIGHT_ROLLOVER_HOUR:
        night = business_now(now)
        s += (
            f". NOTTE CLUB IN CORSO: la serata attuale è quella di "
            f"{night.strftime('%A %-d %B %Y')} — le notti del club ruotano alle 06:00, "
            f"non a mezzanotte. Un evento datato {night.strftime('%-d %B')} è la serata di "
            f"STANOTTE (ancora in corso o appena conclusa), NON 'già passato': controlla la "
            f"sua riga 'Orari:' per dire se è aperto proprio adesso."
        )
    return s


# dd/mm[/aa[aa]] con separatore uniforme (/ - .). Il backreference \2 impone lo
# stesso separatore anche per l'anno ("31/07-26" non aggancia l'anno). L'orario
# ("22:00") non matcha: i due punti non sono tra i separatori.
_NUMERIC_DATE_RE = re.compile(r"\b(\d{1,2})([/\-.])(\d{1,2})(?:\2(\d{2,4}))?\b")

# "sta sera" / "sta notte" staccati: caso reale (mail 31/12, "un tavolo per 5 per sta
# sera al perreo xl") letto senza data → il bot rispondeva col Perreo del 9/1.
_TODAY_TERMS = ["stasera", "stanotte", "oggi", "questa sera", "questa notte", "sta sera",
                "sta notte", "tonight", "tonite", "hoy", "esta noche"]
_TOMORROW_TERMS = ["domani", "domani sera", "domani notte", "tomorrow", "mañana", "manana"]
_WEEKEND_TERMS = ["weekend", "fine settimana", "fin de semana"]

_WEEKDAY_TERMS = {
    # Italian
    "lunedì": 0, "lunedi": 0,
    "martedì": 1, "martedi": 1,
    "mercoledì": 2, "mercoledi": 2,
    "giovedì": 3, "giovedi": 3,
    "venerdì": 4, "venerdi": 4,
    "sabato": 5,
    "domenica": 6,
    # English
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
    "friday": 4, "saturday": 5, "sunday": 6,
    # Spanish
    "lunes": 0, "martes": 1, "miércoles": 2, "miercoles": 2,
    "jueves": 3, "viernes": 4, "sábado": 5, "sabado": 5, "domingo": 6,
}

_IT_MONTHS = {
    "gennaio": 1, "febbraio": 2, "marzo": 3, "aprile": 4,
    "maggio": 5, "giugno": 6, "luglio": 7, "agosto": 8,
    "settembre": 9, "ottobre": 10, "novembre": 11, "dicembre": 12,
}

# Output italiano dei nomi di giorno/mese, INDIPENDENTE dal locale del server:
# strftime("%A"/"%B") darebbe l'inglese ("Sunday"/"July") sui container senza locale
# it_IT, con l'effetto che il bot indovinava il giorno della settimana e sbagliava.
_IT_WEEKDAYS = ["lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"]
_IT_MONTHS_BY_NUM = {num: name for name, num in _IT_MONTHS.items()}


def italian_weekday(d) -> str:
    """Nome italiano del giorno della settimana per una date/datetime."""
    return _IT_WEEKDAYS[d.weekday()]


def format_italian_date(d, with_year: bool = True) -> str:
    """Data in italiano col giorno della settimana, es. 'domenica 19 luglio 2026'.
    Il giorno è calcolato da Python (corretto), così il modello non deve dedurlo."""
    s = f"{italian_weekday(d)} {d.day} {_IT_MONTHS_BY_NUM[d.month]}"
    return f"{s} {d.year}" if with_year else s


def italian_month_year(year: int, month: int) -> str:
    """Es. 'luglio 2026' — per le intestazioni di mese, sempre in italiano."""
    return f"{_IT_MONTHS_BY_NUM[month]} {year}"


_EN_MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10,
    "november": 11, "december": 12,
    # "may" escluso di proposito: troppo ambiguo ("you may", ecc.)
}
_ES_MONTHS = {
    "enero": 1, "febrero": 2, "abril": 4, "mayo": 5, "junio": 6, "julio": 7,
    "septiembre": 9, "octubre": 10, "noviembre": 11, "diciembre": 12,
    # marzo/agosto già in _IT_MONTHS (uguali in spagnolo)
}
_MONTH_NAMES = {**_IT_MONTHS, **_EN_MONTHS, **_ES_MONTHS}

# Parole che NON sono mesi ma ci cadono a un solo errore di distanza. Il fuzzy sui
# mesi serve ai refusi ("agsoto", "setembre"), non deve trasformare il lessico di
# tutti i giorni in una data:
# - la famiglia di "aprire" cade su "aprile", e "a che ora aprite?" è una delle
#   domande più frequenti che riceviamo: ogni volta iniettava aprile nel contesto;
# - "Marco" (nome comunissimo) e "marca" cadono su "marzo"/"march".
_NOT_A_MONTH = {
    "aprite", "aprire", "apriti", "apriamo", "aprono", "aprira", "aprirà", "aprili",
    "marco", "marca", "marchi", "marche",
}


def _edit_distance_le(a: str, b: str, max_d: int) -> bool:
    """True se la distanza di Levenshtein tra a e b è <= max_d (con early-exit)."""
    if abs(len(a) - len(b)) > max_d:
        return False
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        row_best = i
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            v = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            cur.append(v)
            row_best = min(row_best, v)
        if row_best > max_d:
            return False
        prev = cur
    return prev[-1] <= max_d


def extract_query_months(text: str, now: datetime | None = None) -> list[tuple[int, int]]:
    """Mesi citati per NOME nel messaggio (es. "e ad agosto?", "eventi a settembre",
    "in August"), come lista (anno, mese). Serve a mostrare gli eventi di un intero
    mese quando l'utente non dà un giorno preciso: senza questo il bot vede solo la
    finestra breve e dice "non ho eventi per agosto" pur avendo tutto il mese in Sanity.
    Tollera i typo di 1-2 lettere ("agosti", "settembr"). Anno: quest'anno se il mese
    non è già passato, altrimenti l'anno prossimo."""
    now = business_now(now)
    lower = text.lower()

    def _year(mnum: int) -> int:
        return now.year if mnum >= now.month else now.year + 1

    found: list[tuple[int, int]] = []
    for name, mnum in _MONTH_NAMES.items():
        if re.search(rf"\b{name}\b", lower):
            found.append((_year(mnum), mnum))
    # Pass fuzzy: token del messaggio a distanza 1-2 da un nome di mese (>=5 lettere).
    # Cattura i refusi comuni senza allargare troppo (soglia bassa, guardia di lunghezza).
    if not found:
        tokens = {t for t in re.findall(r"[a-zàèéìòù]+", lower)
                  if len(t) >= 5 and t not in _NOT_A_MONTH}
        for name, mnum in _MONTH_NAMES.items():
            if len(name) < 5:
                continue
            # Una sola differenza, ma con le trasposizioni contate come un errore:
            # cattura "agsoto" senza far matchare "giorno" con "giugno".
            if any(abs(len(t) - len(name)) <= 1 and _osa_distance_le(t, name, 1)
                   for t in tokens):
                found.append((_year(mnum), mnum))
    return list(dict.fromkeys(found))


def _next_weekday(now: datetime, target_weekday: int, force_next: bool = False) -> datetime:
    days = (target_weekday - now.weekday()) % 7
    if force_next and days == 0:
        days = 7
    return now + timedelta(days=days)


def _prev_weekday(now: datetime, target_weekday: int) -> datetime:
    """Occorrenza PRECEDENTE del giorno della settimana ("venerdì scorso")."""
    days = (now.weekday() - target_weekday) % 7 or 7
    return now - timedelta(days=days)


# Una data giorno+mese SENZA anno già passata DA POCO (es. "la serata del 4
# settembre" chiesta il 10/9) si riferisce quasi sempre alla serata appena
# passata (foto, fotografo, oggetti smarriti, rimborsi) — NON allo stesso
# giorno dell'anno prossimo. Caso reale: il parser la spostava al 2027 e la
# nota "date passate" non scattava mai ("nessun evento in programma per il
# 2027-09-04"). Solo oltre questa finestra si assume l'anno successivo.
_RECENT_PAST_DAYS = 90


def _resolve_yearless(d: _date, now_date: _date) -> _date:
    if d >= now_date or (now_date - d).days <= _RECENT_PAST_DAYS:
        return d
    try:
        return _date(d.year + 1, d.month, d.day)
    except ValueError:  # 29 febbraio
        return d


_MONTH_WORD_RE = "|".join(sorted((re.escape(m) for m in _MONTH_NAMES), key=len, reverse=True))

# Numero che NON è una data: orari ("23:00"), prezzi ("23€", "23 euro"), quantità
# ("siamo in 23", "23 persone", "23 anni").
# Esclude anche la PRIMA cifra di una data numerica ("il 3/5", "il 31/08/26"): quella
# la gestisce il pass sulle date numeriche, che conosce anche il mese.
_NOT_A_DAY_AFTER = r"(?!\s*[:./-]\s*\d)(?!\s*(?:€|euro|eur\b|persone|person|people|ragazz|amici|anni|years))"
_NOT_A_DAY_BEFORE = r"(?<!€)"


def _osa_distance_le(a: str, b: str, max_d: int) -> bool:
    """Distanza di Damerau-Levenshtein (OSA) <= max_d.

    Conta lo scambio di due lettere adiacenti come UN errore: "agsoto" → "agosto" è
    una trasposizione, cioè il refuso più comune quando si digita in fretta. Serviva
    alzare la soglia a 2 per catturarla, ma a 2 "giorno" matchava "giugno" e "il
    giorno 23" finiva a giugno dell'anno dopo. Con l'OSA la trasposizione costa 1 e
    la collisione sparisce.
    """
    if abs(len(a) - len(b)) > max_d:
        return False
    prev2: list[int] = []
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        row_best = i
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            v = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                v = min(v, prev2[j - 2] + 1)
            cur.append(v)
            row_best = min(row_best, v)
        if row_best > max_d:
            return False
        prev2, prev = prev, cur
    return prev[-1] <= max_d


def _next_day_of_month(now_date, day: int):
    """Prossima occorrenza del giorno `day` a partire da oggi (incluso).

    "il 23" detto il 1° ottobre è il 23 ottobre; detto il 25 ottobre è il 23 novembre.
    Salta i mesi in cui il giorno non esiste (il 31 a novembre → dicembre).
    """
    if not 1 <= day <= 31:
        return None
    year, month = now_date.year, now_date.month
    for _ in range(14):  # abbondante: copre anche il 29 febbraio
        try:
            cand = _date(year, month, day)
        except ValueError:
            cand = None
        if cand is not None and cand >= now_date:
            return cand
        month += 1
        if month > 12:
            month, year = 1, year + 1
    return None


# Feste nominate a parole → giorno della serata. Caso reale IG 19/11: "capodanno" non
# diventava una data, il bot vedeva solo i prossimi 14 giorni e diceva che a Capodanno
# non c'era niente — col Perreo XL New Year's Eve del 31/12 già in vendita.
_HOLIDAYS = {
    (12, 31): r"capodanno|san silvestro|new ?year'?s?( eve)?|nye|veglione|ultimo dell'anno|nochevieja|silvester",
    (10, 31): r"halloween",
    (12, 25): r"natale|christmas|navidad",
    (12, 26): r"santo stefano|boxing day",
    (1, 6): r"epifania|befana",
    (8, 15): r"ferragosto",
}


def _holiday_dates(lower: str, now_date: _date) -> list[str]:
    out = []
    for (month, day), pattern in _HOLIDAYS.items():
        if re.search(rf"\b({pattern})\b", lower):
            # Come le date senza anno: una festa appena passata resta quella (es.
            # "rimborso di halloween" il 2/11), altrimenti la prossima.
            d = _resolve_yearless(_date(now_date.year, month, day), now_date)
            out.append(d.strftime("%Y-%m-%d"))
    return out


def extract_query_dates(text: str, now: datetime | None = None, explicit_only: bool = False) -> list[str]:
    """explicit_only=True: solo date ESPLICITE (numeriche o "31 luglio"), niente
    termini relativi (stasera/domani/weekend/giorni della settimana). Serve quando il
    testo è la STORIA della chat: uno "stasera" detto ieri non è la data di oggi."""
    now = business_now(now)
    lower = text.lower()
    dates = []
    # Le date ISO compaiono anche nei link mappa già inviati in chat. Senza questo
    # pass "2026-12-04" veniva letto come 12 aprile dal parser dd/mm sottostante.
    iso_pattern = r"\b\d{4}-\d{2}-\d{2}\b"
    for match in re.finditer(iso_pattern, lower):
        try:
            dates.append(_date.fromisoformat(match.group()).isoformat())
        except ValueError:
            pass
    lower = re.sub(iso_pattern, " ", lower)
    # Giorni "nudi": restano fuori da explicit_only, come gli altri termini
    # relativi — un "il 23" ripescato dalla storia non e' una data esplicita.
    bare_days: list[str] = []
    # Una festa è una data implicita: non deve precedere una data scritta per
    # esteso ("Natale il 24 dicembre", "Halloween del 31/10/2027").
    holiday_dates = _holiday_dates(lower, now.date())

    if not explicit_only:
        if any(t in lower for t in _TODAY_TERMS):
            dates.append(now.strftime("%Y-%m-%d"))
        if any(t in lower for t in _TOMORROW_TERMS):
            dates.append((now + timedelta(days=1)).strftime("%Y-%m-%d"))
        # "ieri" / "ieri sera" (regex col confine di parola: "pensieri" non deve matchare)
        if re.search(r"\b(ieri|yesterday|ayer)\b", lower):
            dates.append((now - timedelta(days=1)).strftime("%Y-%m-%d"))

        # "prossimo X" / "next X" → salta alla settimana successiva se oggi è già quel giorno
        force_next = bool(re.search(r'\b(prossim\w*|next)\b', lower))
        # "X scorso/passato" / "last X" → occorrenza PRECEDENTE (caso reale:
        # "venerdì scorso" veniva letto come venerdì PROSSIMO)
        force_prev = bool(re.search(r'\b(scors\w*|passat\w*|last)\b', lower))

        # Weekend → sabato + domenica
        if any(t in lower for t in _WEEKEND_TERMS):
            sat = _prev_weekday(now, 5) if force_prev else _next_weekday(now, 5, force_next)
            dates.append(sat.strftime("%Y-%m-%d"))
            dates.append((sat + timedelta(days=1)).strftime("%Y-%m-%d"))

        # GIORNO DEL MESE "NUDO": "il 23", "per il 23", "the 23rd", "sabato 23".
        # Caso reale (IG 1/10): un cliente chiede i biglietti per "the 23rd"; nessuna
        # data veniva risolta, nel contesto c'era solo la finestra di 14 giorni, e il
        # bot gli ha mandato il link di ACQUISTO di un'altra serata (Schranz del 3/10)
        # dicendo poi di non avere quello del 23 — che invece esiste.
        # Guardie: niente orari (23:00), prezzi (23€), quantità (siamo in 23), e niente
        # numeri seguiti da un mese (li gestisce il pass giorno+mese, più preciso).
        bare_day_found = False
        _bare_patterns = (
            rf"\b(?:il|lo|del|dal|per il)\s+(\d{{1,2}})\b(?!\s+(?:{_MONTH_WORD_RE}))",
            rf"\bgiorno\s+(\d{{1,2}})\b(?!\s+(?:{_MONTH_WORD_RE}))",
            rf"\b(?:the|on the)\s+(\d{{1,2}})(?:st|nd|rd|th)\b(?!\s+(?:{_MONTH_WORD_RE}))",
            rf"\b(\d{{1,2}})(?:st|nd|rd|th)\b(?!\s+(?:{_MONTH_WORD_RE}))",
            rf"\b(?:{'|'.join(re.escape(t) for t in _WEEKDAY_TERMS)})\s+(?:il\s+)?(\d{{1,2}})\b(?!\s+(?:{_MONTH_WORD_RE}))",
        )
        for pattern in _bare_patterns:
            for m in re.finditer(_NOT_A_DAY_BEFORE + pattern + _NOT_A_DAY_AFTER, lower):
                d = _next_day_of_month(now.date(), int(m.group(1)))
                if d is not None:
                    bare_days.append(d.strftime("%Y-%m-%d"))
                    bare_day_found = True

        # Giorni della settimana specifici. Se il messaggio portava GIÀ un giorno del
        # mese ("sabato 23"), quello vince: il numero è la data vera, il nome del
        # giorno solo un contorno. Prima "sabato 23" restituiva il sabato successivo,
        # cioè una serata diversa da quella chiesta.
        matched_weekday = False
        for term, weekday in _WEEKDAY_TERMS.items():
            if term in lower:
                matched_weekday = True
                if bare_day_found:
                    continue
                d = _prev_weekday(now, weekday) if force_prev else _next_weekday(now, weekday, force_next)
                dates.append(d.strftime("%Y-%m-%d"))
        # Pass fuzzy sui giorni della settimana ("sbato", "vnerdì"): typo di 1
        # lettera su nomi >=5 lettere. Solo se nessun giorno esatto ha già
        # matchato (evita doppi match sulla stessa parola).
        if not matched_weekday:
            for tok in re.findall(r"[a-zà-ù]{5,10}", lower):
                for term, weekday in _WEEKDAY_TERMS.items():
                    if len(term) >= 5 and _edit_distance_le(tok, term, 1):
                        d = _prev_weekday(now, weekday) if force_prev else _next_weekday(now, weekday, force_next)
                        dates.append(d.strftime("%Y-%m-%d"))
                        break

    # Date esplicite con il mese scritto a parole, in TUTTE le lingue supportate e nei
    # DUE ordini: "15 maggio", "il 15 maggio 2026", "16 October", "16th October",
    # "October 16th", "16 de octubre".
    #
    # Prima qui si iterava solo _IT_MONTHS e solo l'ordine giorno-mese: un cliente
    # inglese che scriveva "the 16th October weekend" non otteneva nessuna data a
    # livello di giorno. Caso reale (IG, 13/9, cliente in viaggio dall'India per il
    # weekend del 16 ottobre): il bot ha risposto che a metà ottobre non aveva nulla
    # in calendario, mentre il 16/10 c'era Nikolina e il 17/10 il Perreo XL.
    # "may" resta escluso da _EN_MONTHS di proposito (troppo ambiguo in inglese).
    _ORD = r"(?:st|nd|rd|th|°)?"
    for month_name, month_num in _MONTH_NAMES.items():
        mn = re.escape(month_name)
        patterns = (
            rf"\b(\d{{1,2}}){_ORD}\s+(?:de\s+|of\s+)?{mn}\b(?:\s+(\d{{4}}))?",
            rf"\b{mn}\s+(?:the\s+)?(\d{{1,2}}){_ORD}\b(?:\s+(\d{{4}}))?",
        )
        for pattern in patterns:
            for m in re.finditer(pattern, lower):
                day = int(m.group(1))
                year = int(m.group(2)) if m.group(2) else now.year
                try:
                    d = _date(year, month_num, day)
                    if not m.group(2):
                        d = _resolve_yearless(d, now.date())
                    dates.append(d.strftime("%Y-%m-%d"))
                except ValueError:
                    pass

    # Pass fuzzy su "giorno + mese col typo" ("il 19 setembre", "3 ottobr"):
    # typo di 1 lettera su nomi di mese >=6 lettere (con 2 scattavano falsi
    # positivi su parole comuni: "costa 5.10 giusto?" matchava "giugno"). Senza questo il giorno si
    # perdeva e restava solo il match a livello di mese: niente dettaglio evento
    # né lookup tavoli per la data chiesta.
    if not dates:
        for m in re.finditer(r"\b(\d{1,2})\s+([a-zà-ù]{5,12})\b", lower):
            word = m.group(2)
            if word in _MONTH_NAMES:
                continue  # già gestito dal pass esatto
            for month_name, month_num in _MONTH_NAMES.items():
                if len(month_name) >= 6 and _edit_distance_le(word, month_name, 1):
                    try:
                        d = _resolve_yearless(_date(now.year, month_num, int(m.group(1))), now.date())
                        dates.append(d.strftime("%Y-%m-%d"))
                    except ValueError:
                        pass
                    break

    # Date NUMERICHE (dd/mm, dd/mm/aa, dd/mm/aaaa, anche con - o .): è il formato più
    # comune in Italia ("la serata del 31/07/26"). Caso reale: la data numerica non
    # veniva parsata → niente lookup eventi né cross-venue, e il bot rispondeva
    # "locale chiuso" ignorando la serata dell'altra sede quel giorno.
    for m in _NUMERIC_DATE_RE.finditer(lower):
        day, sep, month = int(m.group(1)), m.group(2), int(m.group(3))
        year_raw = m.group(4)
        if sep == "." and not year_raw:
            continue  # "5.10" senza anno è quasi sempre un prezzo/orario, non una data
        if not 1 <= month <= 12:
            continue
        year = (2000 + int(year_raw) if len(year_raw) == 2 else int(year_raw)) if year_raw else now.year
        try:
            d = _date(year, month, day)
        except ValueError:
            continue
        if not year_raw:
            d = _resolve_yearless(d, now.date())
        dates.append(d.strftime("%Y-%m-%d"))

    if not dates:
        dates.extend(holiday_dates)

    # Il giorno "nudo" è il segnale più debole: vale solo se nessun pass più preciso
    # (mese a parole, typo sul mese, data numerica) ha prodotto una data. Così
    # "serata del 3 ottobr" resta ottobre e non diventa il prossimo giorno 3.
    if not dates and bare_days:
        dates.extend(bare_days)

    return list(dict.fromkeys(dates))
