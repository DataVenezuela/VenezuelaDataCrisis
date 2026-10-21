"""Tests offline del job de consolidacion (#91): Event/AcopioCenter.

Todo corre contra `FakeInMemoryAdapter`, sin red ni DB real. Cubre los
criterios de aceptacion de #91: 3 aportes con el mismo dedup_hash producen 1
fila canonica; gana el de menor tier; re-correr es idempotente (cada corrida
re-escanea el set completo via cursor keyset y re-upserta el mismo ganador sin
cambiar el resultado); --dry-run no muta el fake. NO hay estado de "consolidado":
el schema real no tiene ``consolidated_at`` y la paginacion la lleva el cursor.
"""

from __future__ import annotations

import logging
import json
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

import scrapers.jobs.consolidation_job as consolidation_job

from scrapers.jobs.consolidation_job import (
    PersonConsolidationConfig,
    SupabasePersonDedupAdapter,
    canonical_from_winner,
    consolidate_entity_type,
    default_tier_rank,
    group_by_dedup_hash,
    main,
    pick_winner,
    run_person_consolidation,
)
from scrapers.jobs.ports import ConsolidationDataPort, FakeInMemoryAdapter, Record

_HASH = "hash-evento-demo"
_HASH_B = "hash-evento-demo-2"


def _event_aporte(
    aporte_id: str,
    dedup_hash: str = _HASH,
    trust_tier: str = "D",
    source_id: str = "fuente-x",
    created_at: str = "2026-06-24T14:00:00Z",
) -> Record:
    return {
        "id": aporte_id,
        "entity_type": "Event",
        "dedup_hash": dedup_hash,
        "trust_tier": trust_tier,
        "source_id": source_id,
        "created_at": created_at,
        "payload": {
            "event_type": "earthquake",
            "location_text": "Ciudad Demo, Estado Demo",
            "date_iso": "2026-06-24T14:32:00Z",
        },
    }


def test_fake_adapter_satisface_el_protocolo() -> None:
    adapter = FakeInMemoryAdapter()
    assert isinstance(adapter, ConsolidationDataPort)


def test_tres_aportes_mismo_hash_una_fila() -> None:
    aportes = [_event_aporte(f"a{i}") for i in range(3)]
    adapter = FakeInMemoryAdapter(aportes)

    summary = consolidate_entity_type(adapter, "Event", batch_size=10)

    assert summary["groups"] == 1
    assert summary["aportes"] == 3
    assert summary["upserts"] == 1
    # Una sola fila canonica por dedup_hash.
    assert len(adapter.canonical) == 1
    assert ("Event", _HASH) in adapter.canonical


def test_gana_el_de_menor_tier() -> None:
    # Decision del equipo (#82): A=1..D=4, GANA EL MENOR (A es la fuente mas
    # confiable), asi que el aporte con tier A gana el grupo.
    aportes = [
        _event_aporte("baja", trust_tier="D", source_id="social"),
        _event_aporte("alta", trust_tier="A", source_id="oficial"),
        _event_aporte("media", trust_tier="C", source_id="ong"),
    ]
    adapter = FakeInMemoryAdapter(aportes)

    consolidate_entity_type(adapter, "Event", batch_size=10)

    canonical = adapter.canonical[("Event", _HASH)]
    assert canonical["winner_aporte_id"] == "alta"


def test_recorrer_dos_veces_no_reprocesa_frontera_persistida() -> None:
    # Option B (#93): la primera corrida persiste la frontera durable; la segunda
    # arranca DESPUES de ella y no re-procesa nada (a diferencia del rescan completo
    # de option A). Esto es lo que evita re-pisar trabajo/decisiones cada 20 min.
    aportes = [_event_aporte(f"a{i}", trust_tier="B") for i in range(3)]
    adapter = FakeInMemoryAdapter(aportes)

    first = consolidate_entity_type(adapter, "Event", batch_size=10)
    canonical_after_first = dict(adapter.canonical)

    second = consolidate_entity_type(adapter, "Event", batch_size=10)

    assert first["groups"] == 1
    assert first["upserts"] == 1
    # La frontera quedo persistida en el fake tras la primera corrida.
    assert adapter.read_cursor("Event") is not None
    # La segunda corrida no ve aportes nuevos: cero trabajo, canonical intacto.
    assert second["groups"] == 0
    assert second["upserts"] == 0
    assert second["batches"] == 0
    assert adapter.canonical == canonical_after_first
    assert len(adapter.canonical) == 1


def test_dry_run_no_muta_el_fake() -> None:
    aportes = [_event_aporte(f"a{i}") for i in range(3)]
    adapter = FakeInMemoryAdapter(aportes)

    summary = consolidate_entity_type(adapter, "Event", batch_size=10, dry_run=True)

    # Se planifico el grupo pero NO se escribio nada.
    assert summary["groups"] == 1
    assert summary["upserts"] == 0
    assert adapter.canonical == {}
    assert adapter.upsert_calls == 0


def test_corrida_previa_se_reprocesa_idempotente() -> None:
    # Grupo 1 ya tenia su fila canonica (simula una corrida previa); grupo 2 es
    # nuevo. Sin estado de "consolidado", la corrida RE-ESCANEA todo: reprocesa el
    # grupo 1 (re-upsert idempotente, mismo ganador) y consolida el grupo 2.
    aportes = [
        _event_aporte("g1a", dedup_hash=_HASH),
        _event_aporte("g1b", dedup_hash=_HASH),
        _event_aporte("g2a", dedup_hash=_HASH_B),
        _event_aporte("g2b", dedup_hash=_HASH_B),
    ]
    adapter = FakeInMemoryAdapter(aportes)
    # Simula que la fila canonica del grupo 1 ya existia de una corrida previa.
    adapter.canonical[("Event", _HASH)] = {"dedup_hash": _HASH, "winner_aporte_id": "g1a"}

    summary = consolidate_entity_type(adapter, "Event", batch_size=10)

    # Ambos grupos se procesan (re-escaneo completo).
    assert summary["groups"] == 2
    assert summary["aportes"] == 4
    assert summary["upserts"] == 2
    assert len(adapter.canonical) == 2
    assert ("Event", _HASH) in adapter.canonical
    assert ("Event", _HASH_B) in adapter.canonical


def test_batches_pequenos_procesan_todo() -> None:
    # 3 grupos distintos, batch_size=1 fuerza multiples iteraciones.
    aportes = [
        _event_aporte("h1", dedup_hash="h1"),
        _event_aporte("h2", dedup_hash="h2"),
        _event_aporte("h3", dedup_hash="h3"),
    ]
    adapter = FakeInMemoryAdapter(aportes)

    summary = consolidate_entity_type(adapter, "Event", batch_size=1)

    assert summary["groups"] == 3
    assert summary["batches"] == 3
    assert len(adapter.canonical) == 3


def test_aportes_sin_dedup_hash_se_ignoran(caplog) -> None:
    aportes = [
        _event_aporte("ok"),
        {
            "id": "sin_hash",
            "entity_type": "Event",
            "dedup_hash": None,
            "created_at": "2026-06-24T14:00:00Z",
            "payload": {},
        },
    ]
    adapter = FakeInMemoryAdapter(aportes)

    caplog.set_level(logging.WARNING, logger="scrapers.jobs.consolidation_job")
    summary = consolidate_entity_type(adapter, "Event", batch_size=10)

    assert summary["groups"] == 1
    assert ("Event", _HASH) in adapter.canonical
    assert "sin_dedup_hash" in caplog.text


def test_acopio_center_tambien_consolida() -> None:
    aportes = [
        {
            "id": f"c{i}",
            "entity_type": "AcopioCenter",
            "dedup_hash": "hash-acopio",
            "trust_tier": "C" if i == 0 else "A",
            "source_id": f"src{i}",
            "created_at": "2026-06-24T10:00:00Z",
            "payload": {"name": "Centro Demo"},
        }
        for i in range(2)
    ]
    adapter = FakeInMemoryAdapter(aportes)

    summary = consolidate_entity_type(adapter, "AcopioCenter", batch_size=10)

    assert summary["groups"] == 1
    assert len(adapter.canonical) == 1
    canonical = adapter.canonical[("AcopioCenter", "hash-acopio")]
    assert canonical["winner_aporte_id"] == "c1"  # tier A gana


class _FailingUpsertAdapter(FakeInMemoryAdapter):
    """Fake que falla el upsert de un dedup_hash puntual (resto OK).

    Simula un fallo parcial de batch (p.ej. un 409/500 de PostgREST en un grupo)
    para verificar que el job NO aborta los grupos siguientes.
    """

    def __init__(self, aportes: list[Record], fail_hash: str) -> None:
        super().__init__(aportes)
        self._fail_hash = fail_hash

    def upsert_canonical(self, entity_type: str, record: Record) -> None:
        if record.get("dedup_hash") == self._fail_hash:
            raise httpx.HTTPError(f"boom en upsert de {self._fail_hash}")
        super().upsert_canonical(entity_type, record)


def test_fallo_de_grupo_no_aborta_los_sanos(caplog: pytest.LogCaptureFixture) -> None:
    # Bloqueante #1: si el upsert de un grupo falla, los demas grupos del batch
    # deben consolidarse igual (analogo a la regla del staging_exporter: el batch
    # avanza pese a fallos parciales). La excepcion NO se propaga.
    aportes = [
        _event_aporte("a1", dedup_hash="ha"),
        _event_aporte("b1", dedup_hash="hb"),
        _event_aporte("c1", dedup_hash="hc"),
    ]
    adapter = _FailingUpsertAdapter(aportes, fail_hash="ha")

    caplog.set_level(logging.ERROR, logger="scrapers.jobs.consolidation_job")
    summary = consolidate_entity_type(adapter, "Event", batch_size=10)

    # Los grupos sanos se consolidan; el que falla NO.
    assert ("Event", "ha") not in adapter.canonical
    assert ("Event", "hb") in adapter.canonical
    assert ("Event", "hc") in adapter.canonical
    assert summary["upserts"] == 2
    # El fallo se cuenta y se loguea. El cursor NO avanza para esta pagina (ver
    # test_fallo_de_grupo_no_avanza_el_cursor): la proxima corrida relee la misma
    # pagina completa y reintenta el grupo fallido, idempotente por on_conflict.
    assert summary["errors"] == 1
    assert "ha" in caplog.text


def test_fallo_de_grupo_no_avanza_el_cursor() -> None:
    # Regresion: si el cursor avanzara SIEMPRE (incluso con un grupo fallido en
    # la pagina), ese grupo quedaria con (created_at, id) por debajo de la nueva
    # frontera y ningun fetch futuro lo volveria a traer: se perderia para
    # siempre en vez de reintentarse. El cursor debe quedarse donde estaba.
    aportes = [
        _event_aporte("a1", dedup_hash="ha"),
        _event_aporte("b1", dedup_hash="hb"),
    ]
    adapter = _FailingUpsertAdapter(aportes, fail_hash="ha")

    summary1 = consolidate_entity_type(adapter, "Event", batch_size=10)
    assert summary1["errors"] == 1
    assert ("Event", "hb") in adapter.canonical
    assert ("Event", "ha") not in adapter.canonical
    assert adapter.read_cursor("Event") is None  # cursor NUNCA avanzo

    # Segunda corrida, ya sin la falla: la pagina completa (incluida "ha") se
    # relee desde el mismo cursor y esta vez se consolida entera.
    adapter._fail_hash = ""  # type: ignore[attr-defined]
    summary2 = consolidate_entity_type(adapter, "Event", batch_size=10)
    assert summary2["errors"] == 0
    assert ("Event", "ha") in adapter.canonical
    assert adapter.read_cursor("Event") is not None  # ahora si avanzo


def test_fallo_de_unico_grupo_cuenta_error_sin_propagar() -> None:
    # Un solo grupo que falla: no propaga, no consolida nada, cuenta el error.
    aportes = [_event_aporte("solo", dedup_hash="ha")]
    adapter = _FailingUpsertAdapter(aportes, fail_hash="ha")

    summary = consolidate_entity_type(adapter, "Event", batch_size=10)

    assert summary["errors"] == 1
    assert summary["upserts"] == 0
    assert adapter.canonical == {}


def test_person_no_admite_automerge() -> None:
    adapter = FakeInMemoryAdapter()
    try:
        consolidate_entity_type(adapter, "Person", batch_size=10)
    except ValueError as exc:
        assert "auto-merge" in str(exc)
    else:  # pragma: no cover - el else solo corre si NO se lanzo
        raise AssertionError("Person deberia rechazar auto-merge")


# --- fetch_person_candidates (FakeInMemoryAdapter) --------------------------

def _fake_person(aporte_id: str, block_keys: list[str]) -> Record:
    return {
        "id": aporte_id,
        "entity_type": "Person",
        "block_keys": block_keys,
        "dedup_hash": None,
        "trust_tier": "B",
    }


def test_fetch_person_candidates_retorna_aportes_con_block_key_solapante() -> None:
    aportes = [
        _fake_person("fp1", ["phon:ev1:abc", "ced:ev1:hmac1"]),
        _fake_person("fp2", ["phon:ev1:abc"]),
        _fake_person("fp3", ["phon:ev1:xyz"]),
    ]
    adapter = FakeInMemoryAdapter(aportes)
    result = adapter.fetch_person_candidates(
        block_keys=["phon:ev1:abc", "ced:ev1:hmac1"],
    )
    ids = {rec["id"] for rec in result}
    assert ids == {"fp1", "fp2"}


def test_fetch_person_candidates_incluye_todos_los_del_bloque() -> None:
    # NO hay estado de "consolidado": el dedup DEBE ver todos los aportes del
    # bloque (incluidos los procesados en corridas previas), o un duplicado nuevo
    # nunca se compararia contra su par historico.
    aportes = [
        _fake_person("fp1", ["phon:ev1:abc"]),
        _fake_person("fp2", ["phon:ev1:abc"]),
    ]
    adapter = FakeInMemoryAdapter(aportes)
    result = adapter.fetch_person_candidates(
        block_keys=["phon:ev1:abc"],
    )
    assert {rec["id"] for rec in result} == {"fp1", "fp2"}


def test_fetch_person_candidates_excluye_otros_entity_types() -> None:
    aportes: list[Record] = [
        {"id": "fev1", "entity_type": "Event", "block_keys": ["phon:ev1:abc"]},
        _fake_person("fp1", ["phon:ev1:abc"]),
    ]
    adapter = FakeInMemoryAdapter(aportes)
    result = adapter.fetch_person_candidates(
        block_keys=["phon:ev1:abc"],
    )
    assert [rec["id"] for rec in result] == ["fp1"]


def test_fetch_person_candidates_block_keys_vacias_retorna_lista_vacia() -> None:
    adapter = FakeInMemoryAdapter([_fake_person("fp1", ["phon:ev1:abc"])])
    assert adapter.fetch_person_candidates(block_keys=[]) == []


# --- Funciones puras --------------------------------------------------------

def test_group_by_dedup_hash_preserva_orden_y_descarta_sin_hash() -> None:
    recs: list[Record] = [
        {"id": "1", "dedup_hash": "a"},
        {"id": "2", "dedup_hash": "b"},
        {"id": "3", "dedup_hash": "a"},
        {"id": "4", "dedup_hash": None},
        {"id": "5"},
    ]
    groups = group_by_dedup_hash(recs)

    assert list(groups.keys()) == ["a", "b"]
    assert [r["id"] for r in groups["a"]] == ["1", "3"]
    assert [r["id"] for r in groups["b"]] == ["2"]


def test_pick_winner_desempate_determinista_por_created_at_y_source_id() -> None:
    # Mismo tier: gana el created_at mas antiguo; luego source_id lexicografico.
    group: list[Record] = [
        {"id": "z", "trust_tier": "B", "created_at": "2026-01-02", "source_id": "z"},
        {"id": "a", "trust_tier": "B", "created_at": "2026-01-01", "source_id": "b"},
        {"id": "b", "trust_tier": "B", "created_at": "2026-01-01", "source_id": "a"},
    ]
    winner = pick_winner(group)
    assert winner["id"] == "b"  # created_at mas antiguo + source_id menor

    # El orden de entrada no cambia el ganador (determinismo).
    winner_reversed = pick_winner(list(reversed(group)))
    assert winner_reversed["id"] == "b"


def test_pick_winner_tier_rank_inyectable() -> None:
    # Un mapeo inverso donde "D" es el mejor (menor rango). Como pick_winner elige
    # el MENOR rango, con este mapeo gana "d"; con el default (A=1) gana "a".
    def inverse_rank(tier: str) -> int:
        return {"D": 1, "C": 2, "B": 3, "A": 4}.get(tier.upper(), 99)

    group: list[Record] = [
        {"id": "a", "trust_tier": "A", "created_at": "x", "source_id": "x"},
        {"id": "d", "trust_tier": "D", "created_at": "x", "source_id": "x"},
    ]
    assert pick_winner(group, tier_rank=inverse_rank)["id"] == "d"
    assert pick_winner(group)["id"] == "a"  # default: A=1 gana (menor)


def test_default_tier_rank_menor_gana() -> None:
    # Decision del equipo (#82): A=1, B=2, C=3, D=4; un tier desconocido cae al
    # peor rango (mayor que D) para que nunca le gane a uno conocido.
    assert default_tier_rank("A") == 1
    assert default_tier_rank("a") == 1
    assert default_tier_rank("D") == 4
    assert default_tier_rank("Z") > default_tier_rank("D")
    assert default_tier_rank("") > default_tier_rank("D")


def test_canonical_from_winner_adjunta_metadata() -> None:
    winner: Record = {
        "id": "w1",
        "dedup_hash": "h",
        "payload": {"event_type": "flood"},
    }
    canonical = canonical_from_winner(winner)
    assert canonical["event_type"] == "flood"
    assert canonical["dedup_hash"] == "h"
    assert canonical["winner_aporte_id"] == "w1"
    assert "dedup_version" in canonical


def test_main_cli_dry_run_retorna_cero() -> None:
    # El PORT por defecto es un fake vacio: la CLI corre sin red y no falla.
    assert main(["--entity-type", "Event", "--dry-run"]) == 0


def test_main_cli_rechaza_batch_size_invalido() -> None:
    assert main(["--batch-size", "0"]) == 2


# --- Person dedup candidates (#92) -----------------------------------------

_EVENT_ID = "8f14e45f-ceea-467e-bd5d-0a4f2e0c1a3a"


def _person_aporte(
    aporte_id: str,
    person_record_id: str,
    name: str = "Juan Perez",
    cedula_hmac: str | None = "same",
    created_at: str = "2024-01-01T00:00:00Z",
    block_keys: list[str] | None = None,
    include_block_keys: bool = True,
    event_id: str = _EVENT_ID,
) -> dict[str, Any]:
    """Fila de aportes con la forma del select embed (ADR 0011 / #337).

    Sobre (id, created_at, block_keys) + objeto ``persons`` con las columnas del
    proxy tipado — exactamente lo que devuelve ``PERSON_EMBED_SELECT``; raw_json
    y columnas inexistentes del proxy (p.ej. phonetic_hash) NO aparecen.
    ``person_record_id`` se acepta por compatibilidad de firma (== aportes.id en
    la PK compartida) pero no viaja en el select.
    """
    del person_record_id
    row = {
        "id": aporte_id,
        "created_at": created_at,
        "persons": {
            "event_id": event_id,
            "full_name": name,
            "cedula_hmac": cedula_hmac,
            "last_known_location": "Caracas, Distrito Capital",
            "age_range": {"min": 25, "max": 35},
            "status": "missing",
        },
    }
    if include_block_keys:
        row["block_keys"] = block_keys or [f"ced:{event_id}:same"]
    return row


class _PersonTransport(httpx.BaseTransport):
    def __init__(
        self,
        batches: list[list[dict[str, Any]]],
        *,
        existing: list[dict[str, Any]] | None = None,
        partners: list[dict[str, Any]] | None = None,
        cursor_rows: list[dict[str, Any]] | None = None,
        cursor_get_status: int = 200,
        cursor_post_status: int = 204,
        watermark_rows: list[dict[str, Any]] | None = None,
        watermark_get_status: int = 200,
        post_status: int = 201,
        patch_candidate_status: int = 204,
        mark_status: int = 204,
    ) -> None:
        self.batches = batches
        self.existing = existing or []
        # Companeros historicos que devuelve el fetch por block_keys (option B, #93).
        # Default [] => sin nuevo-vs-viejo (comportamiento de una sola pagina).
        self.partners = partners or []
        # Frontera durable persistida en consolidation_state. Default [] => sin
        # cursor => read_cursor degrada a scan completo (sentinela inicial).
        self.cursor_rows = cursor_rows or []
        self.cursor_get_status = cursor_get_status
        self.cursor_post_status = cursor_post_status
        # Watermark del materializer (silver_materialize_state, ADR 0011 / #337).
        # Default: un watermark en el futuro lejano, para que los tests que no
        # ejercitan el tope conserven el comportamiento previo (todo visible y
        # frontera persistible).
        self.watermark_rows = watermark_rows if watermark_rows is not None else [{
            "cursor_created_at": "9999-12-31T23:59:59Z",
            "cursor_id": "ffffffff-ffff-ffff-ffff-ffffffffffff",
        }]
        self.watermark_get_status = watermark_get_status
        self.post_status = post_status
        self.patch_candidate_status = patch_candidate_status
        self.mark_status = mark_status
        self.get_urls: list[str] = []
        self.partner_get_urls: list[str] = []
        self.post_bodies: list[Any] = []
        self.patch_urls: list[str] = []
        self.patch_bodies: list[Any] = []
        self.cursor_get_urls: list[str] = []
        self.cursor_post_bodies: list[Any] = []
        self.watermark_get_urls: list[str] = []
        self._batch_idx = 0

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        query = str(request.url.query)
        if request.method == "GET" and path == "/rest/v1/aportes":
            # El fetch de companeros historicos (option B) usa block_keys.cs.[...]
            # en el filtro `or`; el fetch de pagina usa el cursor keyset con
            # order=created_at. Se enrutan por separado para no consumir un batch.
            if "block_keys.cs" in query:
                self.partner_get_urls.append(str(request.url))
                return httpx.Response(200, json=self.partners)
            self.get_urls.append(str(request.url))
            batch = self.batches[self._batch_idx] if self._batch_idx < len(self.batches) else []
            self._batch_idx += 1
            return httpx.Response(200, json=batch)
        if request.method == "GET" and path == "/rest/v1/silver_materialize_state":
            self.watermark_get_urls.append(str(request.url))
            return httpx.Response(self.watermark_get_status, json=self.watermark_rows)
        if request.method == "GET" and path == "/rest/v1/consolidation_state":
            self.cursor_get_urls.append(str(request.url))
            return httpx.Response(self.cursor_get_status, json=self.cursor_rows)
        if request.method == "POST" and path == "/rest/v1/consolidation_state":
            self.cursor_post_bodies.append(json.loads(request.content))
            return httpx.Response(self.cursor_post_status)
        if request.method == "GET" and path == "/rest/v1/dedup_candidates":
            self.get_urls.append(str(request.url))
            return httpx.Response(200, json=self.existing)
        if request.method == "POST" and path == "/rest/v1/dedup_candidates":
            self.post_bodies.append(json.loads(request.content))
            return httpx.Response(self.post_status)
        if request.method == "PATCH" and path == "/rest/v1/dedup_candidates":
            self.patch_urls.append(str(request.url))
            self.patch_bodies.append(json.loads(request.content))
            return httpx.Response(self.patch_candidate_status)
        if request.method == "PATCH" and path == "/rest/v1/aportes":
            self.patch_urls.append(str(request.url))
            return httpx.Response(self.mark_status)
        return httpx.Response(404, json={"error": "not found"})


def _person_client(transport: _PersonTransport) -> httpx.Client:
    return httpx.Client(base_url="https://test.supabase.co", transport=transport)


def _person_config(**overrides: Any) -> PersonConsolidationConfig:
    return PersonConsolidationConfig(
        supabase_url="https://test.supabase.co",
        publishable_key="test-publishable-key",
        consolidation_jwt="test-consolidation-jwt",
        batch_size=int(overrides.get("batch_size", 500)),
        threshold=float(overrides.get("threshold", 0.85)),
    )


def test_person_candidate_payload_matches_master_schema() -> None:
    rows = [
        _person_aporte("a1", "person-1"),
        _person_aporte("a2", "person-2"),
    ]
    transport = _PersonTransport([rows])
    result = run_person_consolidation(_person_config(), client=_person_client(transport))

    assert result.errors == []
    assert result.candidates_inserted_or_updated == 1
    assert len(transport.post_bodies) == 1
    assert isinstance(transport.post_bodies[0], list)
    body = transport.post_bodies[0][0]
    assert body["left_aporte_id"] == "a1"
    assert body["right_aporte_id"] == "a2"
    assert body["blocking_key"] == f"ced:{_EVENT_ID}:same"
    assert body["priority"] == 2
    assert body["touches_gold"] is False
    assert body["decision"] == "pending"
    assert "event_id" not in body
    assert "left_person" not in body
    assert "right_person" not in body


def test_person_cursor_includes_same_timestamp_higher_id() -> None:
    first = [_person_aporte("0001", "person-1")]
    second = [_person_aporte("0002", "person-2", name="Juan Perez Gonzalez")]
    transport = _PersonTransport([first, second, []])
    result = run_person_consolidation(
        _person_config(batch_size=1, threshold=0.99),
        client=_person_client(transport),
    )

    assert result.records_read == 2
    second_fetch = [url for url in transport.get_urls if "/rest/v1/aportes" in url][1]
    # ADR 0011 / #337: la frontera inferior y el tope de watermark viajan como
    # ramas de un and=(...) (PostgREST no admite dos parametros or=).
    assert "and=" in second_fetch
    assert "created_at.gt.2024-01-01T00%3A00%3A00Z" in second_fetch
    assert "and%28created_at.eq.2024-01-01T00%3A00%3A00Z%2Cid.gt.0001%29" in second_fetch


def test_person_upsert_error_does_not_mark_consolidated() -> None:
    rows = [
        _person_aporte("a1", "person-1"),
        _person_aporte("a2", "person-2"),
    ]
    transport = _PersonTransport([rows], post_status=500)
    result = run_person_consolidation(_person_config(), client=_person_client(transport))

    assert result.upsert_errors == 1
    assert result.errors
    assert not any("/rest/v1/aportes" in url for url in transport.patch_urls)


def test_person_batch_lookup_does_not_get_per_candidate() -> None:
    rows = [
        _person_aporte("a1", "person-1"),
        _person_aporte("a2", "person-2"),
        _person_aporte("a3", "person-3"),
    ]
    transport = _PersonTransport([rows])
    result = run_person_consolidation(_person_config(), client=_person_client(transport))

    dedup_gets = [url for url in transport.get_urls if "/rest/v1/dedup_candidates" in url]
    assert result.candidates_inserted_or_updated == 3
    assert len(dedup_gets) == 1
    assert len(transport.post_bodies) == 1
    assert len(transport.post_bodies[0]) == 3


def test_person_existing_candidate_is_idempotent_update() -> None:
    rows = [
        _person_aporte("a1", "person-1"),
        _person_aporte("a2", "person-2"),
    ]
    transport = _PersonTransport(
        [rows],
        existing=[
            {
                "candidate_id": "cand-1",
                "left_aporte_id": "a1",
                "right_aporte_id": "a2",
                "blocking_key": f"ced:{_EVENT_ID}:same",
            }
        ],
    )
    result = run_person_consolidation(_person_config(), client=_person_client(transport))

    assert result.upsert_errors == 0
    assert result.duplicates_skipped == 1
    assert result.candidates_inserted_or_updated == 1
    assert transport.post_bodies == []
    assert any("candidate_id=eq.cand-1" in url for url in transport.patch_urls)


@pytest.mark.parametrize("missing_field", ["blocking_key"])
def test_person_invalid_candidate_payload_is_nonfatal(
    monkeypatch: pytest.MonkeyPatch,
    missing_field: str,
) -> None:
    rows = [
        _person_aporte("bad-1", "person-1"),
        _person_aporte("bad-2", "person-2"),
        _person_aporte("ok-1", "person-3"),
        _person_aporte("ok-2", "person-4"),
    ]
    invalid = {
        "event_id": _EVENT_ID,
        "left_aporte_id": "person-1",
        "right_aporte_id": "person-2",
        "blocking_key": "bad:block",
        "source_record_ids": ["bad-1", "bad-2"],
        "score": 0.95,
        "reasons": {"nombre": 0.4},
        "priority": 1,
    }
    del invalid[missing_field]
    valid = {
        "event_id": _EVENT_ID,
        "left_aporte_id": "person-3",
        "right_aporte_id": "person-4",
        "blocking_key": "ok:block",
        "source_record_ids": ["ok-1", "ok-2"],
        "score": 0.95,
        "reasons": {"nombre": 0.4},
        "priority": 1,
    }

    monkeypatch.setattr(consolidation_job, "find_candidates", lambda *_: [invalid, valid])
    transport = _PersonTransport([rows])
    result = run_person_consolidation(_person_config(), client=_person_client(transport))

    assert result.upsert_errors == 1
    assert any("candidate_payload_error" in error for error in result.errors)
    assert result.candidates_inserted_or_updated == 1
    assert len(transport.post_bodies[0]) == 1
    # El payload invalido no aborta el batch: solo el candidato valido se inserta.
    # La consolidacion nunca escribe en aportes (no hay marcado consolidated_at).
    assert not any("/rest/v1/aportes" in url for url in transport.patch_urls)


def test_person_fatal_upsert_error_aborts_without_marking() -> None:
    rows = [
        _person_aporte("a1", "person-1"),
        _person_aporte("a2", "person-2"),
    ]
    transport = _PersonTransport([rows], post_status=401)
    result = run_person_consolidation(_person_config(), client=_person_client(transport))

    assert result.upsert_errors == 1
    assert result.errors
    assert not any("/rest/v1/aportes" in url for url in transport.patch_urls)


def test_person_fallback_without_block_keys_generates_expected_keys() -> None:
    # Sin block_keys en el sobre, build_blocks reconstruye claves desde las
    # columnas del proxy. Solo la clave fuerte (ced:) es reconstruible: el
    # phonetic_hash no es columna de persons ni de aportes (vive plegado dentro
    # de block_keys desde el ingest), asi que la clave fonetica no se puede
    # regenerar desde el embed. En produccion aportes.block_keys es NOT NULL
    # DEFAULT [] y la fuente de verdad; este fallback cubre mocks/filas raras.
    rows = [
        _person_aporte("a1", "person-1", include_block_keys=False, cedula_hmac="same"),
        _person_aporte("a2", "person-2", include_block_keys=False, cedula_hmac="same"),
    ]
    transport = _PersonTransport([rows])
    result = run_person_consolidation(_person_config(), client=_person_client(transport))

    assert result.candidates_inserted_or_updated == 1
    payloads = transport.post_bodies[0]
    assert {payload["blocking_key"] for payload in payloads} == {
        f"ced:{_EVENT_ID}:same",
    }


def test_person_without_block_keys_and_event_id_generates_no_invalid_keys() -> None:
    rows = [
        _person_aporte("a1", "person-1", include_block_keys=False, event_id=""),
        _person_aporte("a2", "person-2", include_block_keys=False, event_id=""),
    ]
    transport = _PersonTransport([rows])
    result = run_person_consolidation(_person_config(), client=_person_client(transport))

    assert result.blocks == 0
    assert result.candidates_inserted_or_updated == 0
    assert transport.post_bodies == []


# --- Person option B: cursor durable + companeros historicos (#93) -----------

def test_person_new_vs_old_produces_candidate_across_cursor() -> None:
    # CENTERPIECE de option B (#93): un aporte NUEVO (posterior a la frontera)
    # que duplica a uno VIEJO (anterior a la frontera, en otra pagina) DEBE seguir
    # generando una arista. Con frontier-only fallaria (el nuevo solo se compara
    # contra su propia pagina); con el fetch de companeros historicos, pasa.
    block = f"ced:{_EVENT_ID}:same"
    old = _person_aporte("old-1", "person-old", created_at="2024-01-01T00:00:00Z",
                         block_keys=[block])
    new = _person_aporte("new-2", "person-new", name="Juan Perez",
                         created_at="2024-02-01T00:00:00Z", block_keys=[block])
    # La frontera persistida esta ENTRE old y new: fetch_batch solo devuelve `new`.
    transport = _PersonTransport(
        [[new], []],
        partners=[old],  # el fetch por block_keys trae el viejo, ignorando la frontera
        cursor_rows=[{
            "cursor_created_at": "2024-01-15T00:00:00Z",
            "cursor_id": "old-1",
        }],
    )
    result = run_person_consolidation(
        _person_config(threshold=0.5),
        client=_person_client(transport),
    )

    # Se leyo la frontera y el primer fetch de pagina arranca DESPUES de ella.
    assert transport.cursor_get_urls, "no se leyo consolidation_state"
    first_page = transport.get_urls[0]
    assert "created_at.gt.2024-01-15T00%3A00%3A00Z" in first_page
    # El companero historico se pidio por block_keys (ignorando la frontera).
    assert transport.partner_get_urls
    assert "block_keys.cs" in transport.partner_get_urls[0]
    # Y la arista nuevo-vs-viejo se emitio.
    assert result.candidates_inserted_or_updated == 1
    body = transport.post_bodies[0][0]
    assert {body["left_aporte_id"], body["right_aporte_id"]} == {"old-1", "new-2"}


def test_person_frontier_only_would_miss_without_partners() -> None:
    # Control negativo del test anterior: si NO hay companeros historicos (partners
    # vacio), el aporte nuevo solo esta contra si mismo => cero aristas. Demuestra
    # que la completitud viene del fetch de companeros, no de la frontera.
    block = f"ced:{_EVENT_ID}:same"
    new = _person_aporte("new-2", "person-new", created_at="2024-02-01T00:00:00Z",
                         block_keys=[block])
    transport = _PersonTransport([[new], []], partners=[])
    result = run_person_consolidation(
        _person_config(threshold=0.5),
        client=_person_client(transport),
    )
    assert result.candidates_inserted_or_updated == 0
    assert transport.post_bodies == []


def test_person_persists_frontier_after_page() -> None:
    # La corrida persiste la frontera durable (option B) tras cada pagina: el POST
    # a consolidation_state lleva entity_type=person y el keyset de la ultima fila.
    rows = [
        _person_aporte("0001", "person-1", created_at="2024-03-01T00:00:00Z"),
        _person_aporte("0002", "person-2", created_at="2024-03-02T00:00:00Z"),
    ]
    transport = _PersonTransport([rows, []])
    run_person_consolidation(_person_config(), client=_person_client(transport))

    assert transport.cursor_post_bodies, "no se persistio la frontera"
    last = transport.cursor_post_bodies[-1][0]
    assert last["entity_type"] == "person"
    assert last["cursor_created_at"] == "2024-03-02T00:00:00Z"
    assert last["cursor_id"] == "0002"


def test_person_update_candidate_no_resetea_decision() -> None:
    # option B: al actualizar una arista YA existente NO se re-escribe `decision`,
    # asi la revision humana (confirmed/rejected + resolved_by/at) sobrevive a cada
    # corrida. El PATCH solo refresca scoring.
    rows = [_person_aporte("a1", "person-1"), _person_aporte("a2", "person-2")]
    transport = _PersonTransport(
        [rows],
        existing=[{
            "candidate_id": "cand-1",
            "left_aporte_id": "a1",
            "right_aporte_id": "a2",
            "blocking_key": f"ced:{_EVENT_ID}:same",
        }],
    )
    run_person_consolidation(_person_config(), client=_person_client(transport))

    assert transport.patch_bodies, "no hubo PATCH de actualizacion"
    patched = transport.patch_bodies[0]
    assert "decision" not in patched, (
        "update_candidate no debe re-escribir decision (resetearia la revision humana)"
    )
    assert set(patched) == {"score", "reasons", "priority"}


def test_person_cursor_ausente_degrada_a_scan_completo() -> None:
    # Degradacion graciosa (#93): si consolidation_state falta (404), read_cursor
    # devuelve None y la corrida arranca desde el sentinela (scan completo) sin
    # abortar ni 400. El write tampoco aborta.
    rows = [_person_aporte("a1", "person-1"), _person_aporte("a2", "person-2")]
    transport = _PersonTransport(
        [rows, []],
        cursor_get_status=404,
        cursor_post_status=404,
    )
    result = run_person_consolidation(_person_config(), client=_person_client(transport))

    assert result.errors == []
    assert result.records_read == 2
    # Arranco desde el sentinela inicial (no hay frontera).
    first_page = transport.get_urls[0]
    assert "created_at.gt.1970-01-01T00%3A00%3A00Z" in first_page
    assert result.candidates_inserted_or_updated == 1


def test_fetch_partners_trocea_block_keys_grandes() -> None:
    # Guard de escala (#93): una pagina grande produce ~1000 block keys; plegarlas
    # en un solo GET desbordaria el limite de URL del proxy => 414/431 => (como el
    # fetch es NO fatal) degradaria en silencio a bloqueo solo-pagina. Se trocea.
    from scrapers.jobs.consolidation_job import (
        _PARTNER_BLOCK_KEY_CHUNK,
        SupabasePersonDedupAdapter,
    )

    keys = [f"ced:{_EVENT_ID}:k{i}" for i in range(100)]
    # El transport devuelve el mismo companero en cada chunk: el resultado debe
    # venir dedup por id (una sola vez), no repetido por chunk.
    transport = _PersonTransport([], partners=[_person_aporte("p-1", "person-p")])
    adapter = SupabasePersonDedupAdapter(_person_client(transport))
    try:
        partners = adapter.fetch_partners_by_block_keys(keys)
    finally:
        adapter.close()

    expected_chunks = -(-len(keys) // _PARTNER_BLOCK_KEY_CHUNK)  # ceil
    # Se troceo en varios GETs (no un unico request gigante); el numero exacto se
    # deriva del constante para no acoplar el test a su valor puntual.
    assert len(transport.partner_get_urls) == expected_chunks
    assert expected_chunks > 1
    # Ningun GET pliega mas de _PARTNER_BLOCK_KEY_CHUNK clausulas.
    for url in transport.partner_get_urls:
        assert url.count("block_keys.cs") <= _PARTNER_BLOCK_KEY_CHUNK
    # Dedup por id a traves de chunks: el companero aparece una sola vez.
    assert [p["id"] for p in partners] == ["p-1"]


def test_person_partner_fetch_error_es_no_fatal() -> None:
    # Si el fetch de companeros historicos falla, la pagina degrada a bloqueo
    # solo-pagina (no aborta): las aristas nuevo-vs-nuevo se emiten igual y el error
    # queda registrado para visibilidad.
    class _PartnerFailTransport(_PersonTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            if (
                request.method == "GET"
                and request.url.path == "/rest/v1/aportes"
                and "block_keys.cs" in str(request.url.query)
            ):
                return httpx.Response(500, json={"error": "boom"})
            return super().handle_request(request)

    rows = [_person_aporte("a1", "person-1"), _person_aporte("a2", "person-2")]
    transport = _PartnerFailTransport([rows, []])
    result = run_person_consolidation(_person_config(), client=_person_client(transport))

    # Nuevo-vs-nuevo se emitio pese al fallo del fetch de companeros.
    assert result.candidates_inserted_or_updated == 1
    assert any("partner_fetch_error" in msg for msg in result.errors)


# --- Person ADR 0011 (#337): embed del proxy tipado + tope de watermark ------


def test_person_fetch_usa_embed_tipado_sin_raw_json() -> None:
    # ADR 0011 / #337: el dominio entra SOLO por el proxy tipado. El select de
    # pagina y el de companeros piden sobre + persons!inner(...), nunca raw_json
    # ni select=*.
    rows = [_person_aporte("a1", "person-1"), _person_aporte("a2", "person-2")]
    transport = _PersonTransport([rows], partners=[_person_aporte("h1", "person-h")])
    result = run_person_consolidation(_person_config(), client=_person_client(transport))

    assert result.candidates_inserted_or_updated >= 1
    page_select = parse_qs(urlparse(transport.get_urls[0]).query)["select"][0]
    partner_select = parse_qs(urlparse(transport.partner_get_urls[0]).query)["select"][0]
    for select in (page_select, partner_select):
        assert select.startswith("id,created_at,block_keys,persons!inner(")
        assert "raw_json" not in select
        assert select != "*"


def test_read_materialize_watermark_lee_singleton() -> None:
    transport = _PersonTransport(
        [],
        watermark_rows=[{
            "cursor_created_at": "2024-01-06T00:00:00Z",
            "cursor_id": "wm-1",
        }],
    )
    adapter = SupabasePersonDedupAdapter(_person_client(transport))
    try:
        assert adapter.read_materialize_watermark() == ("2024-01-06T00:00:00Z", "wm-1")
    finally:
        adapter.close()
    watermark_url = transport.watermark_get_urls[0]
    assert "/rest/v1/silver_materialize_state" in watermark_url
    assert "cursor_created_at" in watermark_url


def test_read_materialize_watermark_degrada_a_none() -> None:
    # Tabla vacia (nunca corrio el materializer), sin permiso o ausente: en todos
    # los casos el watermark es DESCONOCIDO (None), nunca una excepcion.
    for status, rows in ((200, []), (403, []), (404, [])):
        transport = _PersonTransport([], watermark_rows=rows, watermark_get_status=status)
        adapter = SupabasePersonDedupAdapter(_person_client(transport))
        try:
            assert adapter.read_materialize_watermark() is None
        finally:
            adapter.close()


def test_person_fetch_acotado_al_watermark_del_materializer() -> None:
    # El tope (created_at, id) <= watermark viaja en el and=(...) del fetch de
    # pagina: una fila aun no confirmada por el materializer ni se pide.
    rows = [_person_aporte("a1", "person-1", created_at="2024-01-05T00:00:00Z")]
    transport = _PersonTransport(
        [rows],
        watermark_rows=[{
            "cursor_created_at": "2024-01-07T00:00:00Z",
            "cursor_id": "wm-1",
        }],
    )
    run_person_consolidation(_person_config(), client=_person_client(transport))

    assert transport.watermark_get_urls, "no se leyo silver_materialize_state"
    and_val = parse_qs(urlparse(transport.get_urls[0]).query)["and"][0]
    assert "created_at.lt.2024-01-07T00:00:00Z" in and_val
    assert "id.lte.wm-1" in and_val
    # La frontera persistida es la ultima fila devuelta (<= watermark por
    # construccion del fetch).
    assert transport.cursor_post_bodies
    last = transport.cursor_post_bodies[-1][0]
    assert last["cursor_created_at"] == "2024-01-05T00:00:00Z"


def test_person_watermark_desconocido_no_persiste_frontera() -> None:
    # Sin watermark (tabla ausente) la corrida sigue emitiendo candidatos
    # (idempotentes), pero la frontera NO se persiste: avanzarla sin saber hasta
    # donde proyecto el materializer re-crearia el skip permanente de la fila
    # materializada tarde.
    rows = [_person_aporte("a1", "person-1"), _person_aporte("a2", "person-2")]
    transport = _PersonTransport([rows], watermark_get_status=404)
    result = run_person_consolidation(_person_config(), client=_person_client(transport))

    assert result.candidates_inserted_or_updated == 1
    assert transport.cursor_post_bodies == []
    # Y el fetch va sin tope superior (no hay watermark que aplicar).
    assert "created_at.lt." not in transport.get_urls[0]


def test_person_fila_materializada_tarde_no_se_salta() -> None:
    # CENTERPIECE del tope de watermark (ADR 0011 / #337). `persons` no tiene
    # timestamp: si la frontera avanzara mas alla del watermark, un aporte viejo
    # cuya fila tipada aparece TARDE quedaria detras del cursor y se saltaria
    # para siempre. Con el tope, la corrida 1 se detiene en el watermark y la
    # corrida 2 (watermark ya avanzado) recoge la fila tardia.
    block = f"ced:{_EVENT_ID}:same"
    early = _person_aporte(
        "a1", "person-1", created_at="2024-01-05T00:00:00Z", block_keys=[block]
    )
    late = _person_aporte(
        "b1", "person-2", created_at="2024-01-08T00:00:00Z", block_keys=[block]
    )

    # Corrida 1: el materializer solo confirmo hasta 01-06 (b1 sin fila tipada
    # aun). El fetch acotado devuelve solo a1 y la frontera queda en a1.
    transport1 = _PersonTransport(
        [[early]],
        watermark_rows=[{
            "cursor_created_at": "2024-01-06T00:00:00Z",
            "cursor_id": "wm-1",
        }],
    )
    run_person_consolidation(_person_config(), client=_person_client(transport1))

    and_val = parse_qs(urlparse(transport1.get_urls[0]).query)["and"][0]
    assert "created_at.lt.2024-01-06T00:00:00Z" in and_val
    assert transport1.cursor_post_bodies
    frontier = transport1.cursor_post_bodies[-1][0]
    assert frontier["cursor_created_at"] == "2024-01-05T00:00:00Z"
    assert frontier["cursor_id"] == "a1"

    # Corrida 2: b1 ya materializado y watermark avanzado. El fetch arranca en la
    # frontera persistida (01-05) => b1 cae DENTRO de la ventana (no se salto) y
    # produce la arista contra a1 via companeros historicos.
    transport2 = _PersonTransport(
        [[late]],
        partners=[early],
        cursor_rows=[{
            "cursor_created_at": "2024-01-05T00:00:00Z",
            "cursor_id": "a1",
        }],
        watermark_rows=[{
            "cursor_created_at": "2024-01-09T00:00:00Z",
            "cursor_id": "wm-2",
        }],
    )
    result = run_person_consolidation(_person_config(), client=_person_client(transport2))

    and_val2 = parse_qs(urlparse(transport2.get_urls[0]).query)["and"][0]
    assert "created_at.gt.2024-01-05T00:00:00Z" in and_val2
    assert result.candidates_inserted_or_updated == 1
    body = transport2.post_bodies[0][0]
    assert {body["left_aporte_id"], body["right_aporte_id"]} == {"a1", "b1"}


# --- Person config from_env (analogo a Event/Acopio, review de mayerlim) -----

_PERSON_URL = "https://proj.supabase.co"
_PERSON_PUBLISHABLE_KEY = "publishable-key-xyz"
_PERSON_CONSOLIDATION_JWT = "consolidation-jwt-abc"


def _clear_person_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_PUBLISHABLE_KEY", raising=False)
    monkeypatch.delenv("SUPABASE_CONSOLIDATION_JWT", raising=False)


def test_person_from_env_sin_variables_es_dry_run_info(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Ninguna env seteada (dry-run intencional en dev local): INFO, NO ERROR.
    _clear_person_env(monkeypatch)
    caplog.set_level(logging.DEBUG, logger="scrapers.jobs.consolidation_job")
    assert PersonConsolidationConfig.from_env() is None
    records = [
        r for r in caplog.records if r.name == "scrapers.jobs.consolidation_job"
    ]
    assert records
    assert all(r.levelno < logging.ERROR for r in records)
    assert any(r.levelno == logging.INFO for r in records)


def test_person_from_env_config_parcial_es_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Alguna env seteada y otra faltante (config parcial en prod): ERROR con las
    # faltantes; devuelve None (dry-run) sin abortar.
    _clear_person_env(monkeypatch)
    monkeypatch.setenv("SUPABASE_URL", _PERSON_URL)
    monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", _PERSON_PUBLISHABLE_KEY)
    # falta SUPABASE_CONSOLIDATION_JWT => config parcial
    caplog.set_level(logging.DEBUG, logger="scrapers.jobs.consolidation_job")
    assert PersonConsolidationConfig.from_env() is None
    errors = [
        r for r in caplog.records
        if r.name == "scrapers.jobs.consolidation_job" and r.levelno == logging.ERROR
    ]
    assert errors
    assert any("SUPABASE_CONSOLIDATION_JWT" in r.getMessage() for r in errors)


def test_person_from_env_ok_con_todas_las_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_person_env(monkeypatch)
    monkeypatch.setenv("SUPABASE_URL", _PERSON_URL + "/")
    monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", _PERSON_PUBLISHABLE_KEY)
    monkeypatch.setenv("SUPABASE_CONSOLIDATION_JWT", _PERSON_CONSOLIDATION_JWT)
    config = PersonConsolidationConfig.from_env()
    assert config is not None
    assert config.supabase_url == _PERSON_URL  # trailing slash removido
    assert config.publishable_key == _PERSON_PUBLISHABLE_KEY
    assert config.consolidation_jwt == _PERSON_CONSOLIDATION_JWT


def test_person_from_env_rechaza_http_plano(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Media #2: con todas las vars pero URL http:// (no https), la config Person
    # debe entrar en dry-run (None) para NO mandar apikey/JWT/PII en claro,
    # igual que SupabaseConsolidationConfig.from_env del adapter Event/Acopio.
    _clear_person_env(monkeypatch)
    monkeypatch.setenv("SUPABASE_URL", "http://proj.supabase.co")
    monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", _PERSON_PUBLISHABLE_KEY)
    monkeypatch.setenv("SUPABASE_CONSOLIDATION_JWT", _PERSON_CONSOLIDATION_JWT)
    caplog.set_level(logging.DEBUG, logger="scrapers.jobs.consolidation_job")
    assert PersonConsolidationConfig.from_env() is None
    errors = [
        r for r in caplog.records
        if r.name == "scrapers.jobs.consolidation_job" and r.levelno == logging.ERROR
    ]
    assert errors
    assert any("https" in r.getMessage().lower() for r in errors)


def test_person_from_config_headers_apikey_publishable_bearer_jwt() -> None:
    """El adapter Person manda apikey=publishable y Bearer=JWT (NO la misma key).

    Verifica el patron #200 en el path Person (analogo al test de Event/Acopio):
    from_config arma headers distintos por credencial (apikey != Bearer), sin
    service_role. Se lee el default de headers del httpx.Client, sin abrir red.
    """
    config = PersonConsolidationConfig(
        supabase_url=_PERSON_URL,
        publishable_key=_PERSON_PUBLISHABLE_KEY,
        consolidation_jwt=_PERSON_CONSOLIDATION_JWT,
    )
    adapter = SupabasePersonDedupAdapter.from_config(config)
    try:
        headers = adapter._client.headers
        assert headers["apikey"] == _PERSON_PUBLISHABLE_KEY
        assert headers["Authorization"] == f"Bearer {_PERSON_CONSOLIDATION_JWT}"
        # blindaje anti falso-verde: apikey y Bearer NO son el mismo valor.
        assert headers["apikey"] != _PERSON_CONSOLIDATION_JWT
    finally:
        adapter.close()


def test_person_run_cierra_client_propio(monkeypatch: pytest.MonkeyPatch) -> None:
    # Cuando run_person_consolidation arma el adapter (client=None), es dueno del
    # httpx.Client y debe cerrarlo al terminar (fix de cierre, review de mayerlim).
    closed: list[bool] = []

    def _spy_close(self: SupabasePersonDedupAdapter) -> None:
        closed.append(True)
        self._client.close()

    # fetch_batch vacio => corta al primer batch sin red real. read_cursor tambien
    # se stubbea: sin el, la lectura de la frontera haria un GET real (degradaria a
    # None por NetworkError, pero mejor no tocar la red en un unit test).
    monkeypatch.setattr(
        SupabasePersonDedupAdapter,
        "fetch_batch",
        lambda self, config, cursor: [],
    )
    monkeypatch.setattr(
        SupabasePersonDedupAdapter,
        "read_cursor",
        lambda self, entity_type: None,
    )
    monkeypatch.setattr(SupabasePersonDedupAdapter, "close", _spy_close)

    run_person_consolidation(_person_config())

    assert closed == [True]


def test_person_run_no_cierra_client_inyectado() -> None:
    # Si el caller inyecta el client (tests), run_person_consolidation NO debe
    # cerrarlo: el caller es dueno de su ciclo de vida.
    transport = _PersonTransport([[]])
    client = _person_client(transport)
    run_person_consolidation(_person_config(), client=client)
    # El client sigue usable (no se cerro): un GET no lanza ClosedResourceError.
    assert not client.is_closed
    client.close()
