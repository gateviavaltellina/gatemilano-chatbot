from __future__ import annotations
import json
import logging
import random
import time
from collections import OrderedDict

from fastapi import APIRouter, Request, Response, HTTPException, BackgroundTasks

from config import settings
from webhook_security import verify_meta_signature
from whatsapp.client import send_message, send_document, mark_as_read, get_media_url
from venue.detector import VenueDetector
from venue.classifier import classify_venue
from rag.context_builder import build_rag_context
from ai.claude_client import (
    generate_response, last_api_error, API_ERROR_FALLBACK_PREFIX,
    fetch_image_block, CHAT_IMAGE_NOTE,
)
from notifications.discord import notify_conversation, notify_human_message, notify_escalation
from notifications.discord_bot import is_human_takeover
from notifications.escalation import detect_sensitive
from notifications.debug_trace import record as _trace
from whatsapp.concierge_bridge import request_concierge_reply, split_whatsapp_reply
from whatsapp.staff_router import (
    build_staff_forward,
    forward_staff_webhook,
    normalize_wa_id,
    parse_staff_phones,
)

logger = logging.getLogger(__name__)
router = APIRouter()

# --- Deduplication (FIFO OrderedDict: oldest entry removed first) ---
_processed_ids: OrderedDict[str, float] = OrderedDict()
_MAX_PROCESSED = 10_000


def _mark_processed(msg_id: str) -> bool:
    """Returns True if the message is new. Evicts oldest entries when full."""
    if msg_id in _processed_ids:
        return False
    _processed_ids[msg_id] = time.time()
    while len(_processed_ids) > _MAX_PROCESSED:
        _processed_ids.popitem(last=False)  # FIFO
    return True


# --- Conversation state ---
_conversations: dict[str, dict] = {}
_venue_detector = VenueDetector()
_CONV_TTL = 86400       # 24h
_LAZY_PRUNE_RATE = 0.02  # 2% chance of lazy cleanup per access


def _get_conversation(phone: str) -> dict:
    now = time.time()
    if random.random() < _LAZY_PRUNE_RATE:
        cutoff = now - _CONV_TTL
        stale = [p for p, c in list(_conversations.items()) if c.get("last_seen", 0) < cutoff]
        for p in stale:
            del _conversations[p]
            _drinklist_sent.discard(p)
    if phone not in _conversations:
        _conversations[phone] = {"venue": None, "history": [], "last_seen": now}
    else:
        _conversations[phone]["last_seen"] = now
    return _conversations[phone]


def prune_conversations() -> int:
    cutoff = time.time() - _CONV_TTL
    stale = [p for p, c in _conversations.items() if c.get("last_seen", 0) < cutoff]
    for p in stale:
        del _conversations[p]
    _drinklist_sent.difference_update(stale)
    return len(stale)


def _add_to_history(conv: dict, role: str, content: str, max_history: int) -> None:
    conv["history"].append({"role": role, "content": content})
    if len(conv["history"]) > max_history * 2:
        conv["history"] = conv["history"][-max_history * 2:]


# --- Drinklist (venue-aware) ---
# Config e logica condivise coi canali (vedi notifications/drinklist.py). Su WhatsApp
# alleghiamo il PDF; gli alias _DRINKLISTS/_should_send_drinklist restano per compat.
from notifications.drinklist import (  # noqa: E402
    DRINKLISTS as _DRINKLISTS,
    DRINK_MENUS as _DRINK_MENUS,
    FOOD_MENUS as _FOOD_MENUS,
    should_send_drinklist as _should_send_drinklist,
    should_send_drink_menu as _should_send_drink_menu,
    should_send_food_menu as _should_send_food_menu,
)

_drinklist_sent: set[str] = set()

# --- Ignored phones ---
_ignored_phones: set[str] | None = None


def _get_ignored_phones() -> set[str]:
    global _ignored_phones
    if _ignored_phones is None:
        raw = settings.wa_ignored_phones or ""
        _ignored_phones = {p.strip() for p in raw.split(",") if p.strip()}
    return _ignored_phones


# --- Webhook endpoints ---

@router.get("")
async def verify_webhook(request: Request) -> Response:
    params = dict(request.query_params)
    if params.get("hub.mode") == "subscribe" and params.get("hub.verify_token") == settings.wa_verify_token:
        logger.info("Webhook verificato con successo")
        return Response(content=params.get("hub.challenge"), media_type="text/plain")
    raise HTTPException(status_code=403, detail="Verifica fallita")


@router.post("")
async def receive_webhook(request: Request, background_tasks: BackgroundTasks) -> dict:
    raw = await verify_meta_signature(request)
    try:
        body = json.loads(raw)
    except Exception:
        raise HTTPException(status_code=400, detail="Body non valido")

    # Instagram DM (shared webhook endpoint)
    if body.get("object") == "instagram":
        from instagram.webhook import process_ig_message, process_ig_non_text
        from instagram.accounts import account_venues
        for entry in body.get("entry", []):
            ig_account_id = entry.get("id", "")
            for messaging in entry.get("messaging", []):
                # Ogni evento è isolato: un payload malformato (es. text null) non
                # deve mai far saltare il parsing degli ALTRI messaggi del batch.
                try:
                    msg = messaging.get("message") or {}
                    msg_id = msg.get("mid") or ""
                    sender_id = (messaging.get("sender") or {}).get("id") or ""
                    text = (msg.get("text") or "").strip()
                    ig_bot_ids = account_venues()
                    ig_account_id = (messaging.get("recipient") or {}).get("id") or entry.get("id", "")
                    if ig_account_id not in ig_bot_ids:
                        continue
                    if not sender_id or not msg_id or sender_id in ig_bot_ids or msg.get("is_echo"):
                        continue
                    if not _mark_processed(msg_id):
                        continue
                    attachments = msg.get("attachments") or []
                    att = attachments[0] or {} if attachments else {}
                    chat_image_url = None
                    chat_audio_url = None
                    if att.get("type") == "image":
                        chat_image_url = (att.get("payload") or {}).get("url") or None
                    elif att.get("type") == "audio":
                        chat_audio_url = (att.get("payload") or {}).get("url") or None
                    if text or chat_image_url or chat_audio_url:
                        # testo, foto (vision) o vocale (trascrizione) → pipeline completa
                        background_tasks.add_task(
                            process_ig_message, ig_account_id, sender_id, text,
                            False, None, chat_image_url, chat_audio_url,
                        )
                    elif attachments:
                        # video/condivisione senza testo → fallback gentile,
                        # non silenzio (prima veniva scartato senza risposta)
                        background_tasks.add_task(process_ig_non_text, ig_account_id, sender_id)
                except Exception:
                    logger.exception("IG (endpoint condiviso): evento malformato saltato")
        return {"status": "ok"}

    if body.get("object") != "whatsapp_business_account":
        return {"status": "ignored"}

    # Il callback Meta resta sul chatbot clienti. I soli DM dei numeri staff e
    # gli status di consegna vengono inoltrati al concierge in un payload
    # filtrato e rifirmato: nessun messaggio cliente entra nel prompt staff.
    staff_phones = parse_staff_phones(settings.wa_staff_phones)
    concierge_phones = parse_staff_phones(settings.wa_concierge_phones)
    # Un numero Concierge non deve essere inoltrato anche al precedente
    # assistente staff qualora le due allowlist si sovrappongano.
    staff_forward = build_staff_forward(
        body,
        staff_phones - concierge_phones,
        settings.meta_app_secret,
    )
    if staff_forward:
        if settings.wa_staff_assistant_webhook_url:
            routed_raw, routed_signature = staff_forward
            background_tasks.add_task(
                forward_staff_webhook,
                settings.wa_staff_assistant_webhook_url,
                routed_raw,
                routed_signature,
            )
        else:
            logger.error("Router staff non configurato: manca WA_STAFF_ASSISTANT_WEBHOOK_URL")

    for entry in body.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value") or {}
            phone_number_id = str((value.get("metadata") or {}).get("phone_number_id") or "")
            for msg in value.get("messages") or []:
                # Ogni messaggio è isolato: un payload malformato non deve mai
                # far perdere gli ALTRI messaggi del batch.
                try:
                    msg_id = msg.get("id") or ""
                    if not msg_id or not _mark_processed(msg_id):
                        continue
                    # Messaggio di gruppo (Cloud API Groups): ha un campo group_id.
                    # Ramo separato: solo comandi staff con prefisso, niente flusso 1-1.
                    group_id = msg.get("group_id") or ""
                    if group_id:
                        from whatsapp.group import process_group_message
                        g_text = (msg.get("text") or {}).get("body") or "" if msg.get("type") == "text" else ""
                        background_tasks.add_task(
                            process_group_message, group_id, msg.get("from") or "", msg_id, g_text
                        )
                        continue
                    phone = msg.get("from") or ""
                    if not phone:
                        continue
                    normalized_phone = normalize_wa_id(phone)
                    if normalized_phone in concierge_phones:
                        if msg.get("type") == "text":
                            text = ((msg.get("text") or {}).get("body") or "").strip()
                            if text:
                                background_tasks.add_task(
                                    process_concierge_message,
                                    normalized_phone,
                                    msg_id,
                                    phone_number_id,
                                    text,
                                )
                        else:
                            background_tasks.add_task(
                                process_concierge_non_text,
                                normalized_phone,
                                msg_id,
                            )
                        continue
                    # Fail-closed: un DM staff non deve mai cadere nel prompt del
                    # chatbot clienti, anche se il servizio concierge è offline o
                    # la sua URL è momentaneamente mal configurata.
                    if normalized_phone in staff_phones:
                        continue
                    if msg.get("type") == "text":
                        text = ((msg.get("text") or {}).get("body") or "").strip()
                        if not text:
                            continue
                        background_tasks.add_task(process_message, phone, msg_id, text)
                    elif msg.get("type") == "image":
                        # foto in chat → il bot la SCARICA e la legge con la vision
                        # (screenshot di biglietti, locandine, ricevute...)
                        img = msg.get("image") or {}
                        media_id = img.get("id") or ""
                        caption = (img.get("caption") or "").strip()
                        if media_id:
                            background_tasks.add_task(process_image_message, phone, msg_id, media_id, caption)
                        else:
                            background_tasks.add_task(process_non_text, phone, msg_id, "image")
                    elif msg.get("type") in ("audio", "voice"):
                        # vocale in chat → trascritto (Whisper) e trattato come testo;
                        # se la trascrizione non è configurata/fallisce → fallback gentile
                        aud = msg.get("audio") or msg.get("voice") or {}
                        media_id = aud.get("id") or ""
                        if media_id:
                            background_tasks.add_task(process_audio_message, phone, msg_id, media_id)
                        else:
                            background_tasks.add_task(process_non_text, phone, msg_id, msg.get("type") or "audio")
                    else:
                        # vocali/video/ecc.: niente più silenzio — fallback gentile
                        background_tasks.add_task(process_non_text, phone, msg_id, msg.get("type") or "")
                except Exception:
                    logger.exception("WA: messaggio malformato saltato")

    return {"status": "ok"}


_CONCIERGE_ERROR_REPLY = (
    "Il Concierge è momentaneamente non disponibile. "
    "Riprova tra un minuto: la richiesta non è stata passata al bot clienti."
)
_CONCIERGE_TEXT_ONLY_REPLY = (
    "Il Concierge operativo gestisce qui le richieste testuali. "
    "Scrivimi la domanda in un messaggio e la elaboro subito."
)


async def process_concierge_message(
    phone: str,
    msg_id: str,
    phone_number_id: str,
    text: str,
) -> None:
    """Instrada un DM allowlistato senza consultare takeover o prompt clienti."""
    await mark_as_read(msg_id)
    reply = await request_concierge_reply(
        bridge_url=settings.whatsapp_concierge_bridge_url,
        bridge_secret=settings.whatsapp_concierge_bridge_secret,
        message_id=msg_id,
        sender_wa_id=phone,
        phone_number_id=phone_number_id,
        text=text,
    )
    chunks = split_whatsapp_reply(reply or _CONCIERGE_ERROR_REPLY)
    for chunk in chunks:
        if not await send_message(phone, chunk):
            logger.error("Concierge WhatsApp: invio risposta fallito")
            break


async def process_concierge_non_text(phone: str, msg_id: str) -> None:
    await mark_as_read(msg_id)
    sent = await send_message(phone, _CONCIERGE_TEXT_ONLY_REPLY)
    if not sent:
        logger.error("Concierge WhatsApp: invio richiesta testo fallito")


# --- Messaggi non testuali (vocali, foto, video, documenti...) ---
_NON_TEXT_LABEL = {
    "audio": "vocale", "voice": "vocale", "image": "foto", "video": "video",
    "document": "documento", "sticker": "sticker", "location": "posizione",
    "contacts": "contatto",
}
_NON_TEXT_FALLBACK = {
    "audio": "Ciao! Qui in chat ti rispondo via testo 🙂 Scrivimi pure la tua domanda (eventi, biglietti, tavoli, orari) e ti aiuto subito.",
    "voice": "Ciao! Qui in chat ti rispondo via testo 🙂 Scrivimi pure la tua domanda (eventi, biglietti, tavoli, orari) e ti aiuto subito.",
}
_NON_TEXT_DEFAULT = "Ciao! Scrivimi pure a parole cosa ti serve (evento, biglietti, tavoli, info) e ti rispondo subito 🙂"


async def process_non_text(phone: str, msg_id: str, mtype: str) -> None:
    if phone in _get_ignored_phones():
        return
    await mark_as_read(msg_id)
    conv = _get_conversation(phone)
    venue = conv.get("venue") or "gate_milano"
    label = _NON_TEXT_LABEL.get(mtype, mtype or "allegato")
    if is_human_takeover(phone):
        await notify_human_message(phone, venue, f"[{label}]")
        return
    reply = _NON_TEXT_FALLBACK.get(mtype, _NON_TEXT_DEFAULT)
    sent = await send_message(phone, reply)
    await notify_conversation(phone, venue, f"[{label} ricevuto]", reply, delivered=sent)


# --- Vocali in chat: trascrizione ---

async def process_audio_message(phone: str, msg_id: str, media_id: str) -> None:
    try:
        await _process_audio_message(phone, msg_id, media_id)
    except Exception:
        logger.exception("WA: errore processando il vocale di %s — fallback + alert staff", phone)
        venue = _get_conversation(phone).get("venue") or "gate_milano"
        sent = await send_message(phone, _ERROR_FALLBACK_REPLY)
        await notify_conversation(
            phone, venue, "[🎤 vocale]",
            "[⚠️ ERRORE TECNICO — il bot NON ha risposto al vocale]\n"
            f"Messaggio di cortesia {'inviato' if sent else 'NON inviato'} al cliente.",
            delivered=False,
        )


async def _process_audio_message(phone: str, msg_id: str, media_id: str) -> None:
    """Vocale del cliente: risolve il media WhatsApp, lo scarica (header auth),
    lo TRASCRIVE con Whisper e lo passa alla normale pipeline testo. Se la
    trascrizione non è configurata o fallisce → fallback gentile di sempre."""
    from ai.transcribe import transcribe_audio, transcription_enabled, fetch_media_bytes
    if phone in _get_ignored_phones():
        return
    await mark_as_read(msg_id)
    conv = _get_conversation(phone)

    if is_human_takeover(phone):
        venue = conv.get("venue") or "gate_milano"
        _trace("wa", phone, "[🎤 vocale]", "takeover (bot in pausa)")
        await notify_human_message(phone, venue, "[🎤 vocale]")
        return

    transcript = None
    if transcription_enabled():
        url = await get_media_url(media_id)
        auth = {"Authorization": f"Bearer {settings.wa_access_token}"}
        media = await fetch_media_bytes(url, headers=auth) if url else None
        if media:
            transcript = await transcribe_audio(media[0], media[1])

    if not transcript:
        venue = conv.get("venue") or "gate_milano"
        reply = _NON_TEXT_FALLBACK.get("audio", _NON_TEXT_DEFAULT)
        sent = await send_message(phone, reply)
        await notify_conversation(phone, venue, "[🎤 vocale (non trascritto)]", reply, delivered=sent)
        return

    _trace("wa", phone, transcript, "vocale trascritto")
    # Da qui è un normale messaggio di testo: stessa pipeline (venue, RAG,
    # history, drinklist, escalation, relay — il relay mostra la trascrizione).
    await _process_message(phone, msg_id, transcript)


# --- Foto in chat: vision ---

async def process_image_message(phone: str, msg_id: str, media_id: str, caption: str) -> None:
    try:
        await _process_image_message(phone, msg_id, media_id, caption)
    except Exception:
        logger.exception("WA: errore processando la foto di %s — fallback + alert staff", phone)
        venue = _get_conversation(phone).get("venue") or "gate_milano"
        sent = await send_message(phone, _ERROR_FALLBACK_REPLY)
        await notify_conversation(
            phone, venue, f"[📷 foto]{(' ' + caption) if caption else ''}",
            "[⚠️ ERRORE TECNICO — il bot NON ha risposto alla foto]\n"
            f"Messaggio di cortesia {'inviato' if sent else 'NON inviato'} al cliente.",
            delivered=False,
        )


async def _process_image_message(phone: str, msg_id: str, media_id: str, caption: str) -> None:
    """Foto inviata dal cliente: risolve l'URL del media, la scarica (serve l'header
    di autenticazione Meta) e la passa al modello con la vision. Se il download
    fallisce (media scaduto, video mascherato, errore) ricade sul fallback gentile."""
    if phone in _get_ignored_phones():
        return
    await mark_as_read(msg_id)
    conv = _get_conversation(phone)
    display = f"[📷 foto]{(' ' + caption) if caption else ''}"

    if is_human_takeover(phone):
        venue = conv.get("venue") or "gate_milano"
        _trace("wa", phone, display, "takeover (bot in pausa)")
        await notify_human_message(phone, venue, display)
        return

    url = await get_media_url(media_id)
    auth = {"Authorization": f"Bearer {settings.wa_access_token}"}
    image_block = await fetch_image_block(url, headers=auth) if url else None
    if image_block is None:
        # non scaricabile → stesso fallback delle foto pre-vision, mai silenzio
        venue = conv.get("venue") or "gate_milano"
        reply = _NON_TEXT_DEFAULT
        sent = await send_message(phone, reply)
        await notify_conversation(phone, venue, f"{display} (non scaricabile)", reply, delivered=sent)
        return

    _trace("wa", phone, display, "ricevuto (foto)")
    venue = _venue_detector.detect(caption, conv.get("venue"), conv.get("history", [])) if caption else None
    venue = venue or conv.get("venue")
    if venue is None:
        venue = (await classify_venue(caption) if caption else None) or "gate_milano"
    conv["venue"] = venue

    rag_context, _ = await build_rag_context(venue, caption, history=conv.get("history", []))
    # In history testuale l'immagine non ci sta: resta un segnaposto (+ caption),
    # così i turni successivi sanno che è stata mandata una foto.
    _add_to_history(conv, "user", caption or "[foto inviata dal cliente]", settings.max_history)
    reply = await generate_response(
        usage_channel="whatsapp",
        venue=venue,
        user_message=caption,
        rag_context=rag_context,
        history=conv["history"][:-1],
        image_block=image_block,
        image_note=CHAT_IMAGE_NOTE,
    )
    _add_to_history(conv, "assistant", reply, settings.max_history)

    sent = await send_message(phone, reply)
    _trace("wa", phone, reply, "risposta (foto)", inviata=("SI" if sent else "NO"))

    if caption and (sensitive := detect_sensitive(caption)):
        await notify_escalation(phone, venue, display, sensitive)

    relay_reply = reply
    if reply.startswith(API_ERROR_FALLBACK_PREFIX):
        relay_reply += f"\n\n[⚠️ ERRORE API modello (non mostrato al cliente): {last_api_error() or 'sconosciuto'}]"
    if not sent:
        from whatsapp.client import last_send_error as _wa_send_err
        if _wa_send_err():
            relay_reply += f"\n\n[📤 Errore invio WA: {_wa_send_err()}]"
    await notify_conversation(phone, venue, display, relay_reply, delivered=sent)


# Rete di sicurezza: se la pipeline (RAG/LLM) esplode, il cliente riceve almeno
# un messaggio di cortesia e lo staff un allarme — mai più messaggi senza risposta.
_ERROR_FALLBACK_REPLY = (
    "Scusami, ho avuto un intoppo tecnico proprio ora 🙏 "
    "Riprova a scrivermi tra qualche minuto, oppure ti risponde lo staff appena possibile."
)


async def process_message(phone: str, msg_id: str, text: str) -> None:
    try:
        await _process_message(phone, msg_id, text)
    except Exception:
        logger.exception("WA: errore processando il messaggio di %s — fallback + alert staff", phone)
        venue = _get_conversation(phone).get("venue") or "gate_milano"
        sent = await send_message(phone, _ERROR_FALLBACK_REPLY)
        await notify_conversation(
            phone, venue, text,
            "[⚠️ ERRORE TECNICO — il bot NON ha risposto alla domanda]\n"
            f"Messaggio di cortesia {'inviato' if sent else 'NON inviato'} al cliente.",
            delivered=False,
        )


async def _process_message(phone: str, msg_id: str, text: str) -> None:
    if phone in _get_ignored_phones():
        logger.debug("Messaggio ignorato da numero bot: %s", phone)
        return
    await mark_as_read(msg_id)
    conv = _get_conversation(phone)
    _trace("wa", phone, text, "ricevuto")

    if is_human_takeover(phone):
        venue = conv.get("venue") or "gate_milano"
        _trace("wa", phone, text, "takeover (bot in pausa)")
        await notify_human_message(phone, venue, text)
        return

    venue = _venue_detector.detect(text, conv.get("venue"), conv.get("history", []))
    if venue is None:
        # keyword ambigue → fallback LLM (capisce i luoghi citati), poi default Milano
        venue = await classify_venue(text) or "gate_milano"
    conv["venue"] = venue

    rag_context, _ = await build_rag_context(venue, text, history=conv.get("history", []))

    _add_to_history(conv, "user", text, settings.max_history)
    reply = await generate_response(
        usage_channel="whatsapp",
        venue=venue,
        user_message=text,
        rag_context=rag_context,
        history=conv["history"][:-1],
    )
    _add_to_history(conv, "assistant", reply, settings.max_history)

    sent = await send_message(phone, reply)
    _trace("wa", phone, reply, "risposta", inviata=("SI" if sent else "NO"))

    # Tema sensibile (accessibilità/rimborsi/salute/reclami) → alert staff in parallelo
    sensitive = detect_sensitive(text)
    if sensitive:
        await notify_escalation(phone, venue, text, sensitive)

    lower_text = text.lower()
    lower_reply = reply.lower()
    # Note per il relay Discord: così lo staff vede che è stato allegato un PDF (il
    # documento parte a parte, non è nel testo della risposta).
    relay_notes: list[str] = []
    if sent and _should_send_drinklist(venue, lower_text, lower_reply, phone in _drinklist_sent):
        url, filename = _DRINKLISTS[venue]
        if await send_document(phone, url, filename):
            _drinklist_sent.add(phone)
            relay_notes.append("[📎 Drinklist VIP allegata (PDF)]")

    # Carta drink (prezzi singoli): su richiesta esplicita (o se il bot la offre),
    # allega il PDF del menu.
    if sent and _should_send_drink_menu(venue, lower_text, lower_reply):
        url, filename = _DRINK_MENUS[venue]
        if await send_document(phone, url, filename):
            relay_notes.append("[📎 Carta drink allegata (PDF)]")

    # Menu Food Court: su richiesta esplicita (o se il bot lo offre), allega il PDF.
    if sent and _should_send_food_menu(venue, lower_text, lower_reply):
        url, filename = _FOOD_MENUS[venue]
        if await send_document(phone, url, filename):
            relay_notes.append("[📎 Food menu allegato (PDF)]")

    relay_reply = reply if not relay_notes else reply.rstrip() + "\n\n" + "\n".join(relay_notes)
    # Se è il fallback d'errore del modello, allega allo staff il motivo reale (diagnostica
    # di un guasto sistematico: credito esaurito / modello inesistente / 401), non al cliente.
    if reply.startswith(API_ERROR_FALLBACK_PREFIX):
        relay_reply += f"\n\n[⚠️ ERRORE API modello (non mostrato al cliente): {last_api_error() or 'sconosciuto'}]"
    if not sent:
        # Perché non è partito: l'errore esatto di Meta nel relay (il token può
        # essere valido e l'invio fallire lo stesso), senza leggere i log Railway.
        from whatsapp.client import last_send_error as _wa_send_err
        if _wa_send_err():
            relay_reply += f"\n\n[📤 Errore invio WA: {_wa_send_err()}]"
    await notify_conversation(phone, venue, text, relay_reply, delivered=sent)
