import json
import logging
import random
import time
from collections import OrderedDict

from fastapi import APIRouter, Request, Response, HTTPException, BackgroundTasks

from config import settings
from webhook_security import verify_meta_signature
from rag.context_builder import build_rag_context
from ai.claude_client import (
    generate_response, last_api_error, API_ERROR_FALLBACK_PREFIX,
    fetch_image_block, CHAT_IMAGE_NOTE,
)


def _relay_with_api_error(reply: str, full_reply: str) -> str:
    """Se la risposta è il fallback d'errore del modello, allega allo STAFF (relay
    Discord) il motivo reale dell'errore API — così un guasto sistematico (credito
    esaurito / modello inesistente / 401) è diagnosticabile, senza mostrarlo al cliente."""
    if reply.startswith(API_ERROR_FALLBACK_PREFIX):
        err = last_api_error() or "sconosciuto"
        return f"{full_reply}\n\n[⚠️ ERRORE API modello (non mostrato al cliente): {err}]"
    return full_reply
from notifications.discord import notify_conversation, notify_human_message, notify_escalation
from notifications.discord_bot import is_human_takeover
from notifications.escalation import detect_sensitive
from notifications.drinklist import (
    should_send_drinklist, drinklist_link_message,
    should_send_drink_menu, drink_menu_link_message,
    should_send_food_menu, food_menu_link_message,
)
from notifications.debug_trace import record as _trace
from instagram.client import send_ig_message, react_to_message
from instagram.accounts import account_venues, venue_for_account, _MILANO_IDS, _SARDINIA_IDS

router = APIRouter()
logger = logging.getLogger(__name__)

# --- Deduplication ---
_processed_ids: OrderedDict[str, float] = OrderedDict()
_MAX_PROCESSED = 10_000


def _mark_processed(msg_id: str) -> bool:
    if msg_id in _processed_ids:
        return False
    _processed_ids[msg_id] = time.time()
    while len(_processed_ids) > _MAX_PROCESSED:
        _processed_ids.popitem(last=False)
    return True


# --- Account → venue mapping ---
def _venue_for_account(ig_account_id: str) -> str | None:
    return venue_for_account(ig_account_id)


def _staff_key(ig_account_id: str, sender_id: str) -> str:
    # Mantiene compatibilità con takeover Gate persistiti; festival isolato.
    if _venue_for_account(ig_account_id) == "milano_school_festival":
        return f"ig:{ig_account_id}:{sender_id}"
    return f"ig:{sender_id[:12]}"


# --- Conversation state ---
_ig_conversations: dict[str, dict] = {}
_CONV_TTL = 86400
_LAZY_PRUNE_RATE = 0.02


def _get_conversation(ig_account_id: str, sender_id: str) -> dict:
    key = f"ig_{ig_account_id}_{sender_id}"
    now = time.time()
    if random.random() < _LAZY_PRUNE_RATE:
        cutoff = now - _CONV_TTL
        stale = [k for k, c in list(_ig_conversations.items()) if c.get("last_seen", 0) < cutoff]
        for k in stale:
            del _ig_conversations[k]
    if key not in _ig_conversations:
        _ig_conversations[key] = {"history": [], "last_seen": now}
    else:
        _ig_conversations[key]["last_seen"] = now
    return _ig_conversations[key]


def prune_ig_conversations() -> int:
    cutoff = time.time() - _CONV_TTL
    stale = [k for k, c in _ig_conversations.items() if c.get("last_seen", 0) < cutoff]
    for k in stale:
        del _ig_conversations[k]
    return len(stale)


def _add_to_history(conv: dict, role: str, content: str) -> None:
    conv["history"].append({"role": role, "content": content})
    if len(conv["history"]) > settings.max_history * 2:
        conv["history"] = conv["history"][-settings.max_history * 2:]


# --- Webhook endpoints ---

@router.get("")
async def verify_ig_webhook(request: Request) -> Response:
    params = dict(request.query_params)
    if params.get("hub.mode") == "subscribe" and params.get("hub.verify_token") == settings.wa_verify_token:
        logger.info("Instagram webhook verificato")
        return Response(content=params.get("hub.challenge"), media_type="text/plain")
    raise HTTPException(status_code=403, detail="Verifica fallita")


@router.post("")
async def receive_ig_webhook(request: Request, background_tasks: BackgroundTasks) -> dict:
    raw = await verify_meta_signature(request)
    try:
        body = json.loads(raw)
    except Exception:
        raise HTTPException(status_code=400, detail="Body non valido")

    if body.get("object") != "instagram":
        return {"status": "ignored"}

    for entry in body.get("entry", []):
        events = entry.get("messaging", [])
        for change in entry.get("changes", []):
            if change.get("field") == "messages":
                events.append(change.get("value", {}))

        for event in events:
            # Ogni evento è isolato: un payload malformato (es. text null) non deve
            # mai far perdere gli ALTRI messaggi del batch.
            try:
                ig_account_id = (
                    (event.get("recipient") or {}).get("id") or ""
                    or entry.get("id") or ""
                )
                sender_id = (event.get("sender") or {}).get("id") or ""
                if not sender_id:
                    continue
                all_bot_ids = account_venues()
                if ig_account_id not in all_bot_ids:
                    logger.warning("IG account sconosciuto ignorato: %s", ig_account_id)
                    continue
                if sender_id in all_bot_ids:
                    # Anti-loop: DM in arrivo da un account del GRUPPO (es. staff che
                    # scrive a @gatesardinia da @gatemilano) → ignorato di proposito.
                    # Tracciato, così in !stato si vede che è arrivato ma scartato.
                    _trace("ig", sender_id, ((event.get("message") or {}).get("text") or "")[:80],
                           "scartato: mittente è un account del gruppo (anti-loop)")
                    continue

                # Reaction a una nostra storia/messaggio → reagiamo a nostra volta (no testo)
                reaction = event.get("reaction")
                if reaction:
                    rid = reaction.get("mid") or ""
                    if reaction.get("action") == "react" and rid and _mark_processed(f"rx:{rid}:{sender_id}"):
                        background_tasks.add_task(process_ig_reaction, ig_account_id, sender_id, rid)
                    continue

                msg = event.get("message") or {}
                if msg.get("is_echo"):
                    continue
                text = (msg.get("text") or "").strip()
                msg_id = msg.get("mid") or ""
                if not msg_id:
                    continue
                if not _mark_processed(msg_id):
                    continue

                attachments = msg.get("attachments") or []
                att_type = (attachments[0] or {}).get("type", "") if attachments else ""
                # Risposta a una nostra STORIA: IG manda reply_to.story con l'URL del
                # media. Passiamo l'URL così il bot può VEDERE la storia (evento?
                # assunzioni? promo?) e capire la domanda; se l'immagine non si può
                # scaricare (storia video, errore), resta il flag per l'hint testuale.
                story = (msg.get("reply_to") or {}).get("story") or {}
                is_story_reply = bool(story)
                story_image_url = story.get("url") or None
                # Foto inviata IN CHAT dal cliente (screenshot biglietto, locandina,
                # ricevuta...): l'URL è in attachments[].payload.url → la passiamo al
                # modello con la vision. Distinta dalla story reply (contenuto NOSTRO).
                chat_image_url = None
                chat_audio_url = None
                if att_type == "image" and not is_story_reply:
                    chat_image_url = ((attachments[0] or {}).get("payload") or {}).get("url") or None
                elif att_type == "audio" and not is_story_reply:
                    # vocale in DM → trascritto (Whisper) e trattato come testo
                    chat_audio_url = ((attachments[0] or {}).get("payload") or {}).get("url") or None
                if text or chat_image_url or chat_audio_url:
                    _trace("ig", sender_id, text or ("[vocale]" if chat_audio_url else "[foto]"),
                           "webhook in ingresso", account=ig_account_id)
                    background_tasks.add_task(
                        process_ig_message, ig_account_id, sender_id, text,
                        is_story_reply, story_image_url, chat_image_url, chat_audio_url,
                    )
                elif att_type in ("story_mention", "share"):
                    # menzione/post nella storia → mettiamo un like ❤️ invece di un testo
                    background_tasks.add_task(process_ig_story_mention, ig_account_id, sender_id, msg_id)
                elif attachments:
                    # video/altro in DM → fallback testuale (qui il cliente cerca aiuto)
                    background_tasks.add_task(process_ig_non_text, ig_account_id, sender_id)
            except Exception:
                logger.exception("IG: evento malformato saltato")

    return {"status": "ok"}


# Rete di sicurezza: se la pipeline (RAG/LLM) esplode, il cliente riceve almeno
# un messaggio di cortesia e lo staff un allarme — mai più messaggi spariti nel
# nulla (task in background morto in silenzio: né risposta né notifica).
_ERROR_FALLBACK_REPLY = (
    "Scusami, ho avuto un intoppo tecnico proprio ora 🙏 "
    "Riprova a scrivermi tra qualche minuto, oppure ti risponde lo staff appena possibile."
)


async def process_ig_message(ig_account_id: str, sender_id: str, text: str,
                             is_story_reply: bool = False, story_image_url: str | None = None,
                             chat_image_url: str | None = None,
                             chat_audio_url: str | None = None) -> None:
    if not _venue_for_account(ig_account_id):
        return
    try:
        await _process_ig_message(ig_account_id, sender_id, text, is_story_reply,
                                  story_image_url, chat_image_url, chat_audio_url)
    except Exception:
        logger.exception("IG: errore processando il messaggio di %s — fallback + alert staff", sender_id)
        venue = _venue_for_account(ig_account_id)
        phone = _staff_key(ig_account_id, sender_id)
        context = {"ig_account_id": ig_account_id, "sender_id": sender_id}
        sent = await send_ig_message(ig_account_id, sender_id, _ERROR_FALLBACK_REPLY)
        await notify_conversation(
            phone, venue, text or "[📷 foto]",
            "[⚠️ ERRORE TECNICO — il bot NON ha risposto alla domanda]\n"
            f"Messaggio di cortesia {'inviato' if sent else 'NON inviato'} al cliente.",
            context, delivered=False,
        )


_STORY_REPLY_HINT = (
    "NOTA CONTESTO: l'utente sta rispondendo a una NOSTRA STORIA Instagram, ma tu NON "
    "vedi il contenuto della storia. Quindi una domanda generica (es. 'da che età?', "
    "'stasera?', 'quanto costa?', 'a che ora?', 'come funziona?') NON è per forza "
    "sull'ingresso al locale: potrebbe riferirsi a ciò che c'è nella storia — un evento, "
    "un annuncio di LAVORO/assunzioni, una promo, un giveaway. NON assumere che sia "
    "sull'ingresso: se il riferimento è ambiguo, CHIEDI gentilmente a cosa si riferisce / "
    "cosa diceva la storia, così rispondi giusto. In particolare 'da che età' su una "
    "storia di assunzioni riguarda l'età per LAVORARE (18+), non l'ingresso (16+)."
)


async def _process_ig_message(ig_account_id: str, sender_id: str, text: str,
                              is_story_reply: bool = False, story_image_url: str | None = None,
                              chat_image_url: str | None = None,
                              chat_audio_url: str | None = None) -> None:
    venue = _venue_for_account(ig_account_id)
    conv = _get_conversation(ig_account_id, sender_id)
    phone = _staff_key(ig_account_id, sender_id)
    context = {"ig_account_id": ig_account_id, "sender_id": sender_id}
    display = text or ("[🎤 vocale]" if chat_audio_url else "[📷 foto]")
    _trace("ig", sender_id, display, "ricevuto", venue=venue, account=ig_account_id)

    if is_human_takeover(phone):
        _trace("ig", sender_id, display, "takeover (bot in pausa)")
        await notify_human_message(phone, venue, display, context)
        return

    # Vocale in chat: va trascritto PRIMA di costruire il contesto RAG (che
    # dipende dal testo). Se la trascrizione non è configurata o fallisce e non
    # c'è altro testo → fallback gentile di sempre.
    if chat_audio_url:
        from ai.transcribe import transcribe_audio, transcription_enabled, fetch_media_bytes
        transcript = None
        if transcription_enabled():
            media = await fetch_media_bytes(chat_audio_url)
            if media:
                transcript = await transcribe_audio(media[0], media[1])
        if transcript:
            text = f"{text}\n{transcript}".strip() if text else transcript
            display = f"[🎤 vocale] {transcript}"
            _trace("ig", sender_id, transcript, "vocale trascritto")
        elif not text:
            await process_ig_non_text(ig_account_id, sender_id)
            return

    rag_context, _ = await build_rag_context(venue, text, history=conv.get("history", []))
    # Immagini, due casi distinti:
    # - foto inviata IN CHAT dal cliente → la scarica e la legge (CHAT_IMAGE_NOTE);
    #   se il download fallisce e non c'è testo, fallback gentile (mai silenzio).
    # - risposta a una nostra STORIA → scarica l'immagine della storia; se non si può
    #   (storia video/errore), resta l'hint testuale come ripiego.
    image_block = None
    image_note = None
    if chat_image_url:
        image_block = await fetch_image_block(chat_image_url)
        if image_block is not None:
            image_note = CHAT_IMAGE_NOTE
        elif not text:
            await process_ig_non_text(ig_account_id, sender_id)
            return
    elif story_image_url:
        image_block = await fetch_image_block(story_image_url)
    if is_story_reply and image_block is None:
        story_hint = _STORY_REPLY_HINT
        if venue == "milano_school_festival":
            story_hint = (
                "L'utente risponde a una storia non visibile. Se il riferimento è ambiguo, "
                "chiedi cosa mostra la storia. Non dedurre età, promozioni o altre regole."
            )
        rag_context = f"{story_hint}\n\n---\n\n{rag_context}"

    # In history testuale l'immagine non ci sta: resta un segnaposto, così i turni
    # successivi sanno che è stata mandata una foto.
    _add_to_history(conv, "user", text or "[foto inviata dal cliente]")
    reply = await generate_response(
        usage_channel="instagram",
        venue=venue,
        user_message=text,
        rag_context=rag_context,
        history=conv["history"][:-1],
        image_block=image_block,
        image_note=image_note,
    )
    _add_to_history(conv, "assistant", reply)

    # IG non allega PDF → i link (drinklist bottiglie / carta drink) vanno come testo.
    # Li ACCODIAMO alla risposta in un UNICO messaggio: così non capita che il bot dica
    # "ti mando il link" e poi il messaggio separato non parta. split_for_ig spezza da
    # sé se supera il limite. Il flag drinklist si alza solo a invio riuscito.
    low_t, low_r = text.lower(), reply.lower()
    want_bottle = should_send_drinklist(venue, low_t, low_r, conv.get("drinklist_sent", False))
    want_menu = should_send_drink_menu(venue, low_t, low_r)
    want_food = should_send_food_menu(venue, low_t, low_r)
    links = []
    if want_bottle and (lm := drinklist_link_message(venue)):
        links.append(lm)
    if want_menu and (mm := drink_menu_link_message(venue)):
        links.append(mm)
    if want_food and (fm := food_menu_link_message(venue)):
        links.append(fm)
    full_reply = reply if not links else reply.rstrip() + "\n\n" + "\n\n".join(links)

    sent = await send_ig_message(ig_account_id, sender_id, full_reply)
    _trace("ig", sender_id, full_reply, "risposta", inviata=("SI" if sent else "NO"))
    if sent and want_bottle:
        conv["drinklist_sent"] = True

    sensitive = detect_sensitive(text)
    if sensitive:
        await notify_escalation(phone, venue, text, sensitive, context)

    # Relay Discord: mostra ciò che il cliente ha DAVVERO ricevuto (link drinklist/carta
    # drink accodati inclusi), non la sola risposta LLM — altrimenti lo staff crede che il
    # link non sia partito quando invece è nel messaggio inviato.
    relay_reply = _relay_with_api_error(reply, full_reply)
    if not sent:
        # Perché non è partito: l'errore esatto di Meta nel relay, così lo staff
        # non deve leggere i log Railway (il token può essere valido e l'invio
        # fallire lo stesso: permessi, finestra 24h, restrizioni account).
        from instagram.client import last_send_error
        if last_send_error():
            relay_reply += f"\n\n[📤 Errore invio IG: {last_send_error()}]"
    await notify_conversation(phone, venue, display, relay_reply, context, delivered=sent)


async def process_ig_non_text(ig_account_id: str, sender_id: str) -> None:
    """Allegato IG senza testo (foto/vocale/condivisione): risponde a parole
    invece di lasciare l'utente nel vuoto."""
    venue = _venue_for_account(ig_account_id)
    if not venue:
        return
    conv = _get_conversation(ig_account_id, sender_id)
    phone = _staff_key(ig_account_id, sender_id)
    context = {"ig_account_id": ig_account_id, "sender_id": sender_id}
    if is_human_takeover(phone):
        await notify_human_message(phone, venue, "[allegato]", context)
        return
    reply = "Ciao! Scrivimi pure a parole cosa ti serve (evento, biglietti, tavoli, info) e ti rispondo subito 🙂"
    sent = await send_ig_message(ig_account_id, sender_id, reply)
    await notify_conversation(phone, venue, "[allegato ricevuto]", reply, context, delivered=sent)


async def process_ig_story_mention(ig_account_id: str, sender_id: str, msg_id: str) -> None:
    """Menzione o post che cita @gatemilano nella storia → mettiamo un like ❤️
    invece di un messaggio di testo (più naturale e meno invadente)."""
    venue = _venue_for_account(ig_account_id)
    if not venue:
        return
    phone = _staff_key(ig_account_id, sender_id)
    context = {"ig_account_id": ig_account_id, "sender_id": sender_id}
    if is_human_takeover(phone):
        await notify_human_message(phone, venue, "[menzione storia]", context)
        return
    await react_to_message(ig_account_id, sender_id, msg_id, "love")
    await notify_conversation(phone, venue, "[menzione/post in storia]", "❤️ (reaction)", context)


async def process_ig_reaction(ig_account_id: str, sender_id: str, msg_id: str) -> None:
    """L'utente ha reagito a una nostra storia/messaggio → reagiamo a nostra volta
    con un ❤️, senza inviare testo."""
    venue = _venue_for_account(ig_account_id)
    if not venue:
        return
    phone = _staff_key(ig_account_id, sender_id)
    context = {"ig_account_id": ig_account_id, "sender_id": sender_id}
    if is_human_takeover(phone):
        await notify_human_message(phone, venue, "[reaction storia]", context)
        return
    await react_to_message(ig_account_id, sender_id, msg_id, "love")
    await notify_conversation(phone, venue, "[reaction su storia]", "❤️ (reaction)", context)
