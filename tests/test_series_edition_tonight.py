"""Serie con edizioni dal titolo speciale: "perreo xl" stasera è il New Year's Eve.

Caso reale (mail 31/12, ore 15:23): "un tavolo per 5 per sta sera al perreo xl". Il bot
rispondeva che oggi il Perreo non c'era e mandava i tavoli del 9/1:
- "sta sera" (staccato) non era letto come oggi;
- il nome "PERREO XL" puntava al titolo identico del 9/1, che veniva prima della data
  di stasera, dove c'era il "Perreo XL - New Year's Eve".
"""
import datetime

import pytest

import rag.date_utils as du
from rag import context_builder as cb
from rag import event_store as es

_NOW = datetime.datetime(2026, 12, 31, 15, 23, tzinfo=du._ROME)


def _seed(eid, name, dstr):
    ts = int(datetime.datetime.strptime(dstr, "%Y-%m-%d")
             .replace(tzinfo=datetime.timezone.utc).timestamp())
    es.upsert_event("gate_milano", eid, f"EVENTO: {name}\nData: {dstr}", {
        "type": "event", "source": "sanity", "event_name": name, "date": dstr,
        "date_ts": ts, "venue": "gate_milano", "sanity_id": eid, "ticket_url": "",
    })


@pytest.fixture(autouse=True)
def _store(monkeypatch):
    es._store.clear()
    monkeypatch.setattr(du, "business_now", lambda now=None: _NOW)
    _seed("nye", "Perreo XL - New Year's Eve", "2026-12-31")
    _seed("mid", "A MIDNIGHT W/ MARVELY", "2026-12-31")
    _seed("p9", "PERREO XL", "2027-01-09")
    yield
    es._store.clear()


def test_sta_sera_staccato_e_oggi():
    assert "2026-12-31" in du.extract_query_dates("per sta sera", _NOW)
    assert "2026-12-31" in du.extract_query_dates("sta notte ci siete?", _NOW)


async def test_stasera_al_perreo_e_il_new_years_eve():
    _, dates = await cb.build_rag_context("gate_milano", "che c'è al perreo xl sta sera?")
    assert dates[0] == "2026-12-31"


async def test_senza_data_la_prossima_edizione_viene_prima():
    _, dates = await cb.build_rag_context("gate_milano", "info sul perreo xl")
    assert dates[:2] == ["2026-12-31", "2027-01-09"]
