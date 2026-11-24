"""Triage delle email: cosa può partire da solo e cosa deve passare da una persona.

La regola di fondo è una sola: **nel dubbio, bozza**. Ogni volta che qualcosa non
torna — categoria delicata, mittente strano, allegati, bassa confidenza — si prepara
la risposta ma non si manda.

Le categorie che possono partire da sole sono quelle in cui la risposta è interamente
derivabile da dati che abbiamo e verifichiamo (calendario eventi, disponibilità tavoli
dal sito, policy scritte in knowledge base). Tutto ciò che implica una valutazione, un
impegno economico o una persona in difficoltà resta in mano allo staff.
"""
from __future__ import annotations

from ai.usage import tracked_create

import logging
import re

from ai.claude_client import _client, compat_kwargs, first_text
from config import settings

logger = logging.getLogger(__name__)

# Categorie in cui la risposta è fattuale e verificabile: può partire da sola.
AUTOSEND_CATEGORIES = {
    "orari",            # quando aprite, fino a che ora
    "biglietti",        # prezzi, dove si comprano, link
    "tavoli",           # prezzi, cosa include il minimo, link di prenotazione
    "eta",              # età minima della serata, documento
    "dress_code",
    "come_arrivare",    # indirizzo, mezzi, parcheggio
    "programma",        # che serata c'è il giorno X, line-up
}

# Categorie che preparano SEMPRE una bozza, per quanto il bot sembri sicuro.
REVIEW_CATEGORIES = {
    "accrediti",        # stampa, creator, artisti: è una valutazione dello staff
    "accessibilita",    # disabilità: delicata, e dipende anche dalla venue ospitante
    "rimborsi",         # soldi
    "reclami",          # un cliente arrabbiato non lo gestisce un automatismo
    "lavoro",           # candidature, CV
    "fornitori",        # fatture, amministrazione
    "collaborazioni",   # (storica: ora confluisce in "proposte")
    "privati",          # eventi privati, affitto sala: si tratta
    "altro",
}

# Proposte B2B (artisti, agenzie, piattaforme): risposta di cortesia fissa, decisa con
# lo staff il 13/10. Testo approvato, non generato: per questo può partire da sola.
PROPOSAL_CATEGORY = "proposte"            # artisti, DJ, band, agenzie di booking
COMMERCIAL_CATEGORY = "commerciali"        # portali, servizi, pubblicità, partnership
PROPOSAL_CATEGORIES = {PROPOSAL_CATEGORY, COMMERCIAL_CATEGORY}

# Parole che da sole bastano a mandare in revisione, qualunque sia la categoria.
# Non è una classificazione, è una rete di sicurezza.
_RED_FLAGS = re.compile(
    r"\b(avvocat\w+|legale|diffid\w+|denunc\w+|risarcim\w+|rimbors\w+|"
    r"fattur\w+|iva|bonifico|pagament\w+ non|contest\w+|"
    r"l\.?\s?104|invalidit\w+|disabil\w+|carrozzin\w+|"
    r"minorenn\w+|polizia|carabinier\w+|ambulanz\w+|infortun\w+)\b",
    re.IGNORECASE,
)

# Mittenti a cui non si risponde MAI: automatismi, liste, noi stessi.
_NEVER_REPLY = re.compile(
    r"(no[-_.]?reply|noreply|donotreply|mailer-daemon|postmaster|bounce|"
    r"notification|notifiche|newsletter|automated|automatic)",
    re.IGNORECASE,
)
_OWN_DOMAINS = ("gatemilano.com", "gatesardinia.it", "gatemilano.it")
_AUTO_CATEGORIES = {"CATEGORY_UPDATES", "CATEGORY_PROMOTIONS",
                    "CATEGORY_SOCIAL", "CATEGORY_FORUMS"}

_CLASSIFIER_SYSTEM = """Classifichi le email in arrivo alla casella di un locale notturno.
Rispondi SOLO chiamando lo strumento, senza testo.

Categorie:
- orari: orari di apertura e chiusura
- biglietti: prezzi, dove comprare, prevendite, link
- tavoli: tavoli VIP, minimo di spesa, bottiglie, prenotazione tavolo
- eta: età minima, ingresso minorenni, documenti
- dress_code: abbigliamento, cosa si può indossare
- come_arrivare: indirizzo, mezzi, parcheggio, navette
- programma: che serata c'è in una data, line-up, artisti
- accrediti: richieste di omaggi, stampa, creator, artisti, guestlist
- accessibilita: disabilità, carrozzina, accompagnatore
- rimborsi: soldi indietro, biglietti per serate annullate
- reclami: lamentele, disservizi
- lavoro: candidature, CV, "cerco lavoro"
- fornitori: fatture, amministrazione, pagamenti
- proposte: artisti, DJ, band o agenzie di booking che propongono un artista, un live o una data
- commerciali: aziende, agenzie, portali o piattaforme che vendono o propongono un servizio, pubblicità, inserzioni, software, partnership o collaborazioni commerciali
  (né "proposte" né "commerciali" include chi vuole organizzare un evento privato o aziendale da noi: quello è "privati")
- privati: eventi privati, compleanni organizzati, affitto spazio
- altro: tutto ciò che non rientra sopra, o se non sei sicuro

confidenza: "alta" solo se la categoria è evidente dal testo. Nel dubbio "bassa"."""

_TOOL = {
    "name": "classifica_email",
    "description": "Registra la categoria dell'email.",
    "input_schema": {
        "type": "object",
        "properties": {
            "categoria": {"type": "string"},
            "confidenza": {"type": "string", "enum": ["alta", "bassa"]},
            "domanda": {
                "type": "string",
                "description": "La richiesta del cliente in una frase, come la porresti al bot.",
            },
        },
        "required": ["categoria", "confidenza", "domanda"],
    },
}


def hard_skip(msg: dict, box: str | None = None) -> str:
    """Motivo per cui questa email non va proprio toccata, o "" se si può procedere."""
    # La casella Gmail collegata è personale e riceve anche altro: si tocca solo ciò
    # che è arrivato alla casella del bot (info@, o rimborsi@ per i rimborsi). La query
    # Gmail filtra già, questo è il secondo lucchetto.
    box = (box or settings.mail_from_address).lower()
    addressed = " ".join([*msg.get("delivered_to", []), msg.get("to", ""),
                          msg.get("cc", "")]).lower()
    if box not in addressed:
        return "non indirizzata alla casella del bot"
    sender = msg.get("from_email", "")
    if not sender:
        return "mittente assente"
    if _NEVER_REPLY.search(sender) or _NEVER_REPLY.search(msg.get("from", "")):
        return "mittente automatico"
    if any(sender.endswith("@" + d) for d in _OWN_DOMAINS):
        return "mittente interno"
    if msg.get("list_unsubscribe") or msg.get("precedence", "").lower() in ("bulk", "list", "junk"):
        return "newsletter/lista"
    if msg.get("auto_submitted", "").lower() not in ("", "no"):
        return "messaggio auto-generato"
    # Gmail mette avvisi di servizio, promo e social nelle sue schede: i clienti che
    # scrivono a info@ finiscono in "Principale". Caso reale: Aruba manda ogni giorno
    # "casella quasi piena" a info@, e senza questo filtro il bot avrebbe preparato
    # una bozza di risposta ad Aruba ogni mattina.
    auto_cat = _AUTO_CATEGORIES.intersection(msg.get("label_ids") or [])
    if auto_cat:
        return f"scheda Gmail {sorted(auto_cat)[0]}"
    # Vuota davvero solo se non ha nemmeno allegati: chi chiede un rimborso manda
    # spesso SOLO gli screenshot (caso reale 13/10: richieste scartate in silenzio).
    if not (msg.get("body") or "").strip() and not msg.get("has_attachments"):
        return "corpo vuoto"
    return ""


async def classify(msg: dict) -> dict:
    """{categoria, confidenza, domanda}. Su errore ricade su 'altro' → bozza."""
    model = settings.venue_classifier_model or settings.model
    user = f"Oggetto: {msg.get('subject','')}\n\n{(msg.get('body') or '')[:3000]}"
    try:
        resp = await tracked_create(_client, operation="mail_triage", channel="email",
            model=model,
            max_tokens=300,
            system=_CLASSIFIER_SYSTEM,
            tools=[_TOOL],
            tool_choice={"type": "tool", "name": "classifica_email"},
            messages=[{"role": "user", "content": user}],
            **compat_kwargs(model, 0),
        )
        for block in resp.content:
            if getattr(block, "type", None) == "tool_use":
                out = dict(block.input or {})
                out.setdefault("categoria", "altro")
                out.setdefault("confidenza", "bassa")
                out.setdefault("domanda", msg.get("subject", ""))
                return out
    except Exception as e:
        logger.warning("Classificazione email fallita (→ revisione): %s", e)
    return {"categoria": "altro", "confidenza": "bassa",
            "domanda": msg.get("subject", "")}


def can_send_proposal_reply(msg: dict, verdict: dict) -> tuple[bool, str]:
    """La risposta fissa alle proposte B2B può partire? (mai su dubbi o parole sensibili)"""
    if verdict.get("categoria") not in PROPOSAL_CATEGORIES:
        return False, "non è una proposta"
    if not settings.mail_auto_reply_proposals:
        return False, "risposta automatica alle proposte disattivata"
    if verdict.get("confidenza") != "alta":
        return False, "classificazione incerta"
    found = _RED_FLAGS.search(f"{msg.get('subject','')} {msg.get('body','')}")
    if found:
        return False, f"contiene '{found.group(0)}'"
    return True, ""


def can_autosend(msg: dict, verdict: dict) -> tuple[bool, str]:
    """(si può inviare da soli?, motivo se no)."""
    if settings.mail_draft_only:
        return False, "modalità solo-bozze attiva"
    if verdict.get("categoria") not in AUTOSEND_CATEGORIES:
        return False, f"categoria '{verdict.get('categoria')}' da rivedere"
    if verdict.get("confidenza") != "alta":
        return False, "classificazione incerta"
    if msg.get("has_attachments"):
        return False, "ci sono allegati"
    text = f"{msg.get('subject','')} {msg.get('body','')}"
    found = _RED_FLAGS.search(text)
    if found:
        return False, f"contiene '{found.group(0)}'"
    return True, ""
