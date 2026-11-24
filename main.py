import asyncio
import hmac
import logging
import uvicorn
from contextlib import asynccontextmanager
from fastapi import FastAPI, BackgroundTasks, HTTPException, Request, Depends, Query
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from config import settings
from whatsapp.webhook import router as webhook_router
from instagram.webhook import router as ig_router
from sync.sanity_sync import sync_all_venues as _sanity_sync
from sync.xceed_sync import sync_all_venues as _xceed_sync
from notifications.discord_bot import start as start_discord_bot
import persistence


async def sync_all_venues():
    # I due sync sono isolati: se Sanity solleva, Xceed gira comunque (e viceversa
    # non serve: Xceed è per ultimo). Un crash qui prima azzerava l'intero giro.
    try:
        await _sanity_sync()
    except Exception:
        logger.exception("Sync Sanity fallito — continuo con Xceed")
    try:
        await _xceed_sync()
    except Exception:
        logger.exception("Sync Xceed fallito")


async def sync_watchdog():
    """Rete di sicurezza: se una venue è rimasta SENZA eventi (sync di startup
    fallito, errore prolungato), riprova il sync senza aspettare il cron da 2 ore.
    No-op quando lo store è popolato."""
    from rag.event_store import count
    empty = [v for v in ("gate_milano", "gate_sardinia") if count(v) == 0]
    if empty:
        logger.warning("Watchdog: store eventi vuoto per %s — risincronizzo", ", ".join(empty))
        await sync_all_venues()


async def cancellation_recheck():
    """Annullamenti fuori sync: ricontrolla SOLO il flag 'canceled' su TicketSMS per
    gli eventi futuri ancora attivi. Il sync completo gira ogni 2 ore: un evento
    annullato in biglietteria dentro quella finestra lasciava il bot a dire
    'confermato!' (caso reale Artie 5ive 20/8). Se trova annullamenti nuovi
    rilancia subito il sync completo, che rimarca documenti e metadata."""
    from sync.sanity_sync import find_new_ticketsms_cancellations
    found = await find_new_ticketsms_cancellations()
    if found:
        logger.warning("Annullamenti rilevati fuori sync: %s — sync completo", ", ".join(found))
        await sync_all_venues()


async def nightly_cleanup():
    from whatsapp.webhook import prune_conversations
    from instagram.webhook import prune_ig_conversations
    wa = prune_conversations()
    ig = prune_ig_conversations()
    logger.info("Cleanup notturno: rimossi %d conversazioni WA e %d IG inattive", wa, ig)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
logger = logging.getLogger(__name__)

scheduler = AsyncIOScheduler(timezone="Europe/Rome")
_ready = False


async def _init_background():
    global _ready
    logger.info("Avvio inizializzazione in background...")
    # Ripristina lo stato conversazioni salvato (se PERSIST_DIR è configurato),
    # così un riavvio/deploy non azzera storia chat e human takeover.
    persistence.load_state()
    # Carica i token IG rinnovati dal volume (se presenti), altrimenti usa le env var.
    from instagram import token_store
    token_store.load()
    try:
        # Sync ogni 2 ore, H24. Lo staff di un club pubblica gli eventi di SERA/NOTTE:
        # il vecchio schema (08-23 + 04:00) lasciava un buco 22:00→04:00→08:00 in cui
        # un evento appena pubblicato restava invisibile al bot per ore.
        scheduler.add_job(
            sync_all_venues,
            CronTrigger(hour="*/2", minute=0),
            id="sanity_sync_hourly",
            replace_existing=True,
        )
        # Watchdog: se lo store eventi di una venue è vuoto (startup sync fallito),
        # riprova ogni 10 minuti invece di aspettare il cron.
        scheduler.add_job(
            sync_watchdog,
            CronTrigger(minute="*/10"),
            id="sync_watchdog",
            replace_existing=True,
        )
        # Ricontrollo annullamenti TicketSMS ogni 10 min (offset di 5 per non
        # sovrapporsi al sync delle ore pari): chiude la finestra di 2 ore in cui
        # un evento annullato in biglietteria restava "confermato" per il bot.
        scheduler.add_job(
            cancellation_recheck,
            CronTrigger(minute="5,15,25,35,45,55"),
            id="cancellation_recheck",
            replace_existing=True,
        )
        # Health check token Meta (IG/WA) e MCP Xceed ogni ora: un token scaduto fa
        # fallire TUTTI gli invii (o i rimborsi) — meglio un alert proattivo che
        # scoprirlo da un cliente.
        from notifications.token_health import check_tokens
        scheduler.add_job(
            check_tokens,
            CronTrigger(minute=30),
            id="token_health",
            replace_existing=True,
        )
        # Auto-rinnovo token Instagram (scadono ~60gg): settimanale, margine enorme.
        from instagram.token_refresh import refresh_all as _refresh_ig_tokens
        scheduler.add_job(
            _refresh_ig_tokens,
            CronTrigger(day_of_week="mon", hour=5, minute=0),
            id="ig_token_refresh",
            replace_existing=True,
        )
        scheduler.add_job(
            nightly_cleanup,
            CronTrigger(hour=4, minute=5),
            id="nightly_cleanup",
            replace_existing=True,
        )
        # Risponditore email su info@ (no-op se MAIL_AUTORESPONDER_ENABLED è False).
        # Ogni 5 minuti: una mail non è una chat, nessuno si aspetta la risposta al
        # secondo, e un giro corto tiene bassa la coda senza martellare le API Gmail.
        from mail.responder import run_once as _mail_run
        scheduler.add_job(
            _mail_run,
            CronTrigger(minute="*/5"),
            id="mail_autoresponder",
            replace_existing=True,
        )
        # Risposte dei clienti a george@ nelle conversazioni del bot.
        from mail.followups import run_once as _followups_run
        scheduler.add_job(
            _followups_run,
            CronTrigger(minute="4-59/5"),
            id="mail_followups",
            replace_existing=True,
        )
        # Rimborsi (rimborsi@): verifica le richieste e le porta su Discord istruite.
        from mail.refunds import run_once as _refunds_run
        scheduler.add_job(
            _refunds_run,
            CronTrigger(minute="2-59/5"),
            id="refunds",
            replace_existing=True,
        )
        # Salvataggio periodico dello stato conversazioni (no-op se PERSIST_DIR vuoto)
        scheduler.add_job(
            persistence.save_state,
            CronTrigger(minute="*/5"),
            id="persist_state",
            replace_existing=True,
        )
        scheduler.start()
        logger.info("Scheduler avviato con %d job", len(scheduler.get_jobs()))
    except Exception:
        logger.exception("Errore avvio scheduler — riprovo sync diretto")
    # Sync di startup DIRETTO, non via scheduler: il vecchio job "date" usava
    # datetime.now() naive (orologio container = UTC) su scheduler Europe/Rome →
    # APScheduler lo leggeva come ora di Roma, cioè 2 ore nel passato → misfire
    # scartato: su Railway il sync di startup NON PARTIVA MAI e il bot restava
    # senza eventi fino al primo cron utile.
    # Railway must keep the previous deployment serving while the new process
    # populates its in-memory calendar. An empty partial calendar is not ready.
    await sync_all_venues()
    asyncio.create_task(start_discord_bot())
    _ready = True
    logger.info("Bot pronto. In ascolto su porta %d", settings.port)


@asynccontextmanager
async def lifespan(app: FastAPI):
    asyncio.create_task(_init_background())
    yield
    persistence.save_state()  # snapshot finale prima dello stop (deploy/riavvio)
    scheduler.shutdown()
    logger.info("Bot fermato.")


_warned_no_debug_key = False


async def require_debug_key(key: str = "") -> None:
    """Protegge gli endpoint /debug/*. Se DEBUG_KEY è configurata, richiede ?key=.
    Se vuota, resta aperto (retro-compatibile) ma logga un warning una volta."""
    secret = settings.debug_key
    if not secret:
        global _warned_no_debug_key
        if not _warned_no_debug_key:
            logger.warning("DEBUG_KEY non configurata — endpoint /debug/* NON protetti. "
                           "Impostala in produzione (i /debug mostrano contenuti dei DM).")
            _warned_no_debug_key = True
        return
    if not hmac.compare_digest(key, secret):
        raise HTTPException(status_code=403, detail="debug key non valida")


app = FastAPI(title="Gate Milano WhatsApp Bot", version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")
app.include_router(webhook_router, prefix="/webhook")
app.include_router(ig_router, prefix="/webhook/instagram")


def _git_sha() -> str:
    """SHA del commit in esecuzione, per verificare che un fix sia DEPLOYATO
    (il bot gira su un Mac via launchd / su Railway: il push su GitHub da solo
    non aggiorna nulla). Railway inietta la env var; sul Mac usiamo git."""
    import os, subprocess
    for var in ("RAILWAY_GIT_COMMIT_SHA", "GIT_SHA"):
        if os.environ.get(var):
            return os.environ[var][:12]
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=os.path.dirname(os.path.abspath(__file__)), text=True, timeout=3,
        ).strip()
    except Exception:
        return "unknown"


_GIT_SHA = _git_sha()


@app.get("/health")
async def health():
    return JSONResponse(
        {"status": "ok" if _ready else "starting", "model": settings.model, "version": _GIT_SHA},
        status_code=200 if _ready else 503,
    )


@app.post("/sync/xceed")
async def trigger_sync():
    await sync_all_venues()
    return {"status": "sync completato"}


def _verify_sanity_secret(request: Request, key: str) -> None:
    """Protegge /webhook/sanity con un secret condiviso. Accetta il token via header
    X-Webhook-Secret, Authorization: Bearer <token>, o query ?key=. Se il secret non
    è configurato salta la verifica (retro-compatibile, ma logga un warning)."""
    secret = settings.sanity_webhook_secret
    if not secret:
        logger.warning(
            "SANITY_WEBHOOK_SECRET non configurato — /webhook/sanity NON protetto. "
            "Imposta SANITY_WEBHOOK_SECRET in produzione."
        )
        return
    provided = request.headers.get("X-Webhook-Secret") or key or ""
    if not provided:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            provided = auth.split(" ", 1)[1]
    if not hmac.compare_digest(provided, secret):
        raise HTTPException(status_code=403, detail="secret non valido")


@app.post("/webhook/sanity")
async def sanity_webhook(request: Request, background_tasks: BackgroundTasks, key: str = ""):
    """Endpoint per webhook Sanity CMS — sync immediato quando un evento viene
    pubblicato/modificato, senza aspettare il polling. Protetto da SANITY_WEBHOOK_SECRET."""
    _verify_sanity_secret(request, key)
    background_tasks.add_task(sync_all_venues)
    return {"status": "sync scheduled"}


@app.get("/debug/events", dependencies=[Depends(require_debug_key)])
async def debug_events():
    from rag.event_store import count
    from sync.sanity_sync import get_last_sync_status
    return {
        "gate_milano": count("gate_milano"),
        "gate_sardinia": count("gate_sardinia"),
        # Esito dell'ultimo sync Sanity per venue (ok/fetched/indexed/skipped_bad/
        # error/at): dice PERCHÉ una venue è eventualmente senza eventi.
        "last_sync": get_last_sync_status(),
    }


@app.get("/debug/last-messages", dependencies=[Depends(require_debug_key)])
async def debug_last_messages():
    """Ultimi messaggi in arrivo e loro esito — per capire in 5 secondi se un DM
    di prova ARRIVA al bot e cosa succede dopo (ricezione vs invio vs takeover)."""
    from notifications.debug_trace import recent
    return {"events": recent()}


@app.post("/debug/refresh-tokens", dependencies=[Depends(require_debug_key)])
async def debug_refresh_tokens():
    """Forza il rinnovo dei token Instagram adesso (oltre al job settimanale).
    Ritorna {venue: rinnovato?}. Utile per verificare il meccanismo su richiesta."""
    from instagram.token_refresh import refresh_all
    return {"refreshed": await refresh_all()}


@app.post("/debug/sync", dependencies=[Depends(require_debug_key)])
async def debug_sync():
    """Forza SUBITO un sync completo da Sanity (oltre al job ogni 2h). Utile dopo aver
    creato/modificato un evento in Studio per vederlo nel bot senza aspettare. Ritorna
    il conteggio eventi per venue e l'esito dell'ultimo sync."""
    from sync.sanity_sync import sync_all_venues, get_last_sync_status
    from rag.event_store import count
    await sync_all_venues()
    return {
        "synced": True,
        "gate_milano": count("gate_milano"),
        "gate_sardinia": count("gate_sardinia"),
        "last_sync": get_last_sync_status(),
    }


@app.get("/debug/tokens", dependencies=[Depends(require_debug_key)])
async def debug_tokens():
    """Verifica AL MOMENTO la validità dei token Meta (IG/WA) e riporta l'esito.
    true = valido, false = scaduto/non valido, null = check non concludente."""
    from notifications.token_health import check_tokens
    return {"tokens": await check_tokens()}


@app.get("/debug/context", dependencies=[Depends(require_debug_key)])
async def debug_context(venue: str = "gate_sardinia", text: str = "che eventi ci sono sabato?"):
    """Diagnostica: il contesto RAG COMPLETO che il bot vedrebbe per un messaggio.
    Permette di distinguere subito 'l'evento non è nello store' (problema sync/dati)
    da 'c'è ma il bot risponde male' (problema prompt), senza attendere un cliente."""
    from rag.context_builder import build_rag_context
    from rag.event_store import count
    ctx, dates = await build_rag_context(venue, text)
    return {"venue": venue, "events_in_store": count(venue), "query_dates": dates, "context": ctx}


@app.get("/debug/ai-usage", dependencies=[Depends(require_debug_key)])
async def debug_ai_usage(days: int = Query(7, ge=1, le=90)):
    from ai.usage import report
    return report(days)


@app.get("/debug/prompt", dependencies=[Depends(require_debug_key)])
async def debug_prompt(venue: str = "gate_sardinia", text: str = "ciao"):
    """Il system prompt COMPLETO che il bot invia a Claude per questo messaggio.
    Da copiare nella Console Anthropic (campo System) per testare/ritoccare i
    comportamenti sul prompt VERO. Nessun segreto: solo regole + knowledge + contesto."""
    from ai.claude_client import build_system_blocks
    from rag.context_builder import build_rag_context
    from rag.date_utils import format_current_datetime
    rag_ctx, _ = await build_rag_context(venue, text)
    dt = format_current_datetime()  # stessa stringa (con rollover notte) del path reale
    blocks = build_system_blocks(venue, rag_ctx, dt)
    return {
        "venue": venue,
        "model": settings.model,
        "user_message_example": text,
        "system_prompt": "\n\n".join(b["text"] for b in blocks),
    }


@app.get("/debug/mail", dependencies=[Depends(require_debug_key)])
async def debug_mail(run: bool = False):
    """Stato del risponditore email, e un giro a richiesta (?run=true).

    Serve a vedere com'è configurato PRIMA di accenderlo, e poi a provarlo una volta
    senza aspettare il cron."""
    from mail import gmail_client, responder
    out = {
        "attivo": settings.mail_autoresponder_enabled,
        "solo_bozze": settings.mail_draft_only,
        "credenziali_gmail": gmail_client.configured(),
        "casella": settings.mail_from_address,
        "risponde_come": settings.mail_reply_as,
        "max_per_giro": settings.mail_max_per_run,
        "solo_ultimi_giorni": settings.mail_max_age_days,
        "categorie_auto": sorted(__import__("mail.triage", fromlist=["x"]).AUTOSEND_CATEGORIES),
    }
    if gmail_client.configured():
        try:
            out["invia_come_ok"] = await gmail_client.can_send_as(settings.mail_reply_as)
        except Exception as e:
            out["invia_come_ok"] = f"errore: {str(e)[:120]}"
    if run:
        out["giro"] = await responder.run_once()
    return out


@app.get("/debug/refunds", dependencies=[Depends(require_debug_key)])
async def debug_refunds(run: bool = False, mcp_tools: bool = False, probe: str = "",
                        recheck_all: bool = False, inoltra_vecchie: bool = False):
    """Stato dei rimborsi automatici; ?run=true fa un giro, ?mcp_tools=true elenca gli
    strumenti dell'MCP di Xceed (per collegare il rimborso vero e proprio)."""
    from mail import refunds, xceed_mcp
    out = {
        "attivo": settings.refunds_enabled,
        "casella": settings.refund_inbox,
        "finestra_giorni": settings.refund_window_days,
        "rimborso_automatico": settings.refund_auto_execute,
        "xceed_api_key": bool(settings.xceed_api_key),
        "xceed_mcp": xceed_mcp.configured(),
        "xceed_mcp_strumento_rimborso": settings.xceed_mcp_refund_tool or None,
    }
    if mcp_tools and xceed_mcp.configured():
        try:
            out["mcp_tools"] = [
                {"name": t.get("name"), "description": (t.get("description") or "")[:300],
                 "params": list(((t.get("inputSchema") or {}).get("properties") or {}).keys())}
                for t in await xceed_mcp.list_tools()]
        except Exception as e:
            out["mcp_tools"] = f"errore: {str(e)[:200]}"
    if recheck_all or inoltra_vecchie:
        # In background: una decina di analisi con allegati richiede qualche minuto.
        # Le schede aggiornate arrivano su Discord man mano. Con inoltra_vecchie le
        # richieste valide oltre la finestra Xceed vengono inoltrate e il cliente avvisato.
        import asyncio
        asyncio.create_task(refunds.recheck_all(forward_old=inoltra_vecchie))
        out["riverifica"] = ("avviata" + (" con inoltro a Xceed delle richieste valide"
                             if inoltra_vecchie else "") + ": schede su Discord nei prossimi minuti")
    if probe:
        from mail.xceed_tickets import probe as _probe
        out["probe"] = await _probe(probe)
    if run:
        out["giro"] = await refunds.run_once()
    return out


@app.get("/debug/vip", dependencies=[Depends(require_debug_key)])
async def debug_vip(venue: str = "gate_milano", text: str = "vorrei un tavolo vip"):
    from rag.context_builder import build_rag_context
    ctx, dates = await build_rag_context(venue, text)
    lines = [l for l in ctx.split("\n") if "Prenota" in l or "TAVOLI" in l or "NON DISPONIBILE" in l]
    return {"query_dates": dates, "vip_lines": lines, "context_preview": ctx[:800]}


@app.get("/debug/vip/raw", dependencies=[Depends(require_debug_key)])
async def debug_vip_raw():
    import re, httpx
    from rag.vip_tables import _extract_slug_id, _fetch_uuid_for_numeric_id, _fetch_bottleservice
    from rag.event_store import _store, _today_start_utc
    from config import settings

    ticket_url = ""
    today_ts = _today_start_utc()
    for e in sorted(_store.get("gate_milano", []), key=lambda x: x["metadata"].get("date_ts", 0)):
        meta = e["metadata"]
        if meta.get("type") == "event" and meta.get("date_ts", 0) >= today_ts and "xceed" in meta.get("ticket_url", ""):
            ticket_url = meta["ticket_url"]
            break

    if not ticket_url:
        return {"error": "no xceed ticket_url found", "today_ts": today_ts, "events_count": len(_store.get("gate_milano", []))}

    slug, numeric_id = _extract_slug_id(ticket_url)
    uuid = await _fetch_uuid_for_numeric_id(numeric_id, settings.xceed_api_key)
    offers = await _fetch_bottleservice(uuid, settings.xceed_api_key) if uuid else []
    return {
        "ticket_url": ticket_url,
        "slug": slug,
        "numeric_id": numeric_id,
        "uuid": uuid,
        "offers_count": len(offers),
        "first_offer": offers[0] if offers else None,
        "api_key_set": bool(settings.xceed_api_key),
    }


@app.get("/eval/correction-cases")
async def correction_cases_export(key: str = ""):
    """Espone gli eval case approvati (per l'importer locale). Protetto da token."""
    from rag import corrections
    if not settings.eval_export_token:
        raise HTTPException(status_code=404)
    if key != settings.eval_export_token:
        raise HTTPException(status_code=403)
    return {"cases": corrections.get_approved_cases()}


@app.get("/eval/corrections")
async def corrections_export(key: str = ""):
    """Espone le correzioni approvate (regole) per il consolidamento locale. Protetto da token."""
    from rag import corrections
    if not settings.eval_export_token:
        raise HTTPException(status_code=404)
    if key != settings.eval_export_token:
        raise HTTPException(status_code=403)
    return {"corrections": corrections.get_approved_corrections()}


if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=settings.port, reload=False)
