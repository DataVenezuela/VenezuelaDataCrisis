"""Adapter concreto de `ConsolidationDataPort` contra Supabase PostgREST.

Faceta #91 del EPIC #82: auto-merge de Event/AcopioCenter por dedup_hash. Este
adapter implementa el acceso a datos REAL del job (`consolidation_job`) contra la
Data API de Supabase (PostgREST), corriendo desde GitHub Actions con acceso
DIRECTO (no via Vercel), segun la decision del equipo (Mathias, #82).

Espeja el patron de `scrapers/exporters/staging_exporter.py`:
  - `SupabaseConsolidationConfig.from_env` entra en dry-run (devuelve None) si
    faltan las env vars, distinguiendo el dry-run intencional (ninguna seteada)
    de una config parcial en prod (loguea a ERROR las faltantes).
  - Exige HTTPS: nunca manda la key ni datos sobre HTTP plano.
  - El `httpx.Client` es inyectable via el constructor (`client=`) para tests
    offline con `httpx.MockTransport`, igual que el exporter.
  - `follow_redirects=False`: httpx NO descarta cabeceras custom (apikey /
    Authorization) al seguir un redirect cross-host, asi que un 30x filtraria la
    credencial; el endpoint es fijo y un redirect inesperado se trata como error.
  - Reintentos con `backoff_delay` en status transitorios y errores de red.

Variables de entorno (patron acordado en #200)
----------------------------------------------
El auth sigue el patron de rol dedicado + JWT acordado en #200 (ver el comentario
de cierre): NADA de service_role en el path de consolidacion. Se leen:
  - ``SUPABASE_URL``: base de la Data API (PostgREST) del proyecto.
  - ``SUPABASE_PUBLISHABLE_KEY``: va en el header ``apikey`` (identifica el
    proyecto; NO otorga permisos por si sola: la seguridad la da RLS).
  - ``SUPABASE_CONSOLIDATION_JWT``: JWT HS256 con claim ``role=consolidation_job``,
    va en ``Authorization: Bearer <...>``. El adapter SOLO lo LEE del entorno; NO
    lo firma. PostgREST valida la firma local y hace SET ROLE al rol del claim.
``consolidate.yml`` (workflow, #96) es quien debera inyectarlos.

DEPENDENCIA DE BACKEND (critico)
--------------------------------
Este auth depende de una migracion de backend (en DataVenezuela/dataVenezuela)
que cree el rol ``consolidation_job`` (NOBYPASSRLS + grant al authenticator +
policies dedicadas TO consolidation_job sobre events/acopio_centers/
dedup_candidates/dedup_decisions y SELECT sobre aportes) y de la credencial
``SUPABASE_CONSOLIDATION_JWT``, ambos AUN INEXISTENTES. Sin esa migracion los
requests contra Supabase real dan permission-denied. El cambio de credencial NO
altera el criterio de winner-selection/trust_tier ni el schema.

FIDELIDAD DE SCHEMA (critico)
-----------------------------
El mapeo se construye contra el schema REAL del backend
(DataVenezuela/dataVenezuela supabase/migrations 0001/0004/0008/0009), NO contra
supuestos. Ver ``_CANONICAL_COLUMNS`` y ``fetch_aportes_page`` para las
columnas exactas. IMPORTANTE: ``aportes.trust_tier`` NO existe en ninguna
migracion publicada; la decision del equipo (tier como columna de aportes,
A=1..D=4, menor gana) DEPENDE de una migracion de backend aun pendiente. El
adapter degrada de forma segura si falta (ver ``_MISSING_TRUST_TIER``). Lo mismo
aplica a ``fetched_at`` y ``confidence_score``, que en el schema real viven en
otras tablas (person_sources / persons / acopio_centers), no en ``aportes``.

RUTA DE LECTURA (ADR 0011 / #337)
---------------------------------
El consolidador NUNCA pide ni parsea ``aportes.raw_json``: selecciona solo
columnas del sobre (``_ENVELOPE_SELECT``) y, para person, trae el dominio
UNICAMENTE via embed del proxy tipado (``PERSON_EMBED_SELECT``,
``persons!inner(...)``, PK compartida ``persons.person_record_id = aportes.id``).
Menos superficie de PII en memoria y payloads mucho menores (el peso de
``raw_json`` con ``select=*`` alimento el statement timeout 57014 del fetch de
companeros, ver PR #334).
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

from scrapers.adapters._shared import backoff_delay
from scrapers.adapters.http_client import USER_AGENT
from scrapers.jobs.ports import Record

log = logging.getLogger(__name__)

# --- Endpoints PostgREST ----------------------------------------------------
_APORTES_PATH = "/rest/v1/aportes"

# Cursor durable por entity_type (option B, #93). Mirror de silver_materialize_state
# del materializer, pero con PK = entity_type (una fila por slug event/acopio/person)
# en vez de singleton. La consolidacion arranca desde esta frontera cada corrida,
# de modo que solo procesa aportes NUEVOS (no reescanea todo ni resetea decisiones
# de revision). El DDL va en el cuerpo del PR; el mantenedor lo aplica primero.
_CURSOR_PATH = "/rest/v1/consolidation_state"
_CURSOR_UPSERT_PATH = "/rest/v1/consolidation_state?on_conflict=entity_type"

# Hint de rol para los WARN de permiso: el job corre como consolidation_job (no
# scraper_ingest); un 401/403 sobre consolidation_state es un grant faltante de ese rol.
_ROLE_HINT = "revisar grants de consolidation_job"

# Nombre interno del tipo (Event/AcopioCenter) -> (slug de aportes.entity_type,
# path PostgREST de la tabla canonica). Los slugs replican _ENTITY_TYPE_SLUGS del
# staging_exporter y el enum del backend (0008): "event" | "acopio_center" | "person".
_ENTITY_TABLES: dict[str, tuple[str, str]] = {
    "Event": ("event", "/rest/v1/events"),
    "AcopioCenter": ("acopio_center", "/rest/v1/acopio_centers"),
}

# Inverso de _ENTITY_TABLES: slug de DB ("event", "acopio_center", "person") ->
# nombre interno del tipo ("Event", "AcopioCenter", "Person"). Person no entra
# al auto-merge de #91 pero si al fetch de candidatos de #92, por eso se
# agrega manualmente.
_SLUG_TO_ENTITY: dict[str, str] = {
    slug: name for name, (slug, _) in _ENTITY_TABLES.items()
}
_SLUG_TO_ENTITY["person"] = "Person"

# Columnas canonicas reales de cada tabla (supabase/migrations 0004 + dedup_hash
# de 0009). El upsert proyecta el payload del ganador SOLO sobre estas columnas:
# nunca inventa columnas (evita el falso-verde #90/#104/#187). dedup_hash se
# fuerza aparte (es el on_conflict), asi que no se lista aqui.
_CANONICAL_COLUMNS: dict[str, frozenset[str]] = {
    # public.events (0004) + dedup_hash (0009).
    "Event": frozenset(
        {
            "name",
            "event_type",
            "occurred_at",
            "affected_states",
            "magnitude",
            "depth_km",
            "status",
            "external_ids",
        }
    ),
    # public.acopio_centers (0004) + dedup_hash (0009).
    "AcopioCenter": frozenset(
        {
            "event_id",
            "name",
            "location",
            "confidence_score",
            "status",
            "needs",
            "last_verified_at",
            "managing_org",
            "contact_hmac",
            "contact_masked",
            "capacity",
            "current_load",
        }
    ),
}

# Campos que el job necesita del aporte, mapeados a los nombres del Record que
# consume la logica pura (pick_winner). Las claves son los nombres REALES de
# columna de public.aportes (0001 + 0008); los valores son las claves del Record.
# ADR 0011 / #337: raw_json ya NO se mapea (el consolidador no lo pide ni lo
# parsea; el dominio entra solo por los proxies tipados).
# trust_tier / fetched_at / confidence_score se agregan aparte porque NO son
# columnas garantizadas de aportes (ver docstring del modulo).
_APORTE_FIELD_MAP: dict[str, str] = {
    "id": "id",
    "created_at": "created_at",
    "source_id": "source_id",
    "entity_type": "entity_type",
    "dedup_hash": "dedup_hash",
}

# Columnas del sobre de aportes que el consolidador pide explicitamente
# (ADR 0011 / #337): el dominio no viaja aqui — nada de raw_json. Todas existen
# en el schema real (guard en test_supabase_adapter_contract).
_ENVELOPE_SELECT = "id,created_at,source_id,entity_type,dedup_hash,block_keys"

# Proxy tipado de person (ADR 0011 / #337): columnas de public.persons que el
# scoring de dedup consume (scrapers/dedup/similarity.py + blocking.py, ver
# docs/schema.md). El consolidador las trae UNICAMENTE via embed del proxy:
# como persons.person_record_id (PK) = aportes.id (PK compartida), PostgREST
# detecta la relacion uno-a-uno y devuelve el embed como objeto. El !inner
# ademas filtra aportes aun no materializados (sin fila proxy no hay dominio
# que puntuar); el tope de watermark del caller garantiza que eso sea latencia,
# no perdida.
PERSON_PROXY_COLUMNS: tuple[str, ...] = (
    "event_id",
    "full_name",
    "cedula_hmac",
    "cedula_partial",
    "cedula_partial_pattern",
    "identity_kind",
    "age_range",
    "last_known_location",
    "status",
)
PERSON_EMBED_SELECT = (
    "id,created_at,block_keys,persons!inner(" + ",".join(PERSON_PROXY_COLUMNS) + ")"
)


def flatten_person_embed(row: dict[str, object]) -> dict[str, object]:
    """Aplana el embed ``persons`` de una fila de aportes al nivel superior.

    La logica pura de dedup (build_blocks / similarity_score) lee los campos
    tipados como claves de primer nivel; esta funcion funde el objeto embebido
    con el sobre. El sobre tiene precedencia ante una colision de claves (id,
    created_at y block_keys son del sobre por contrato). PostgREST devuelve el
    embed uno-a-uno como objeto; se tolera tambien lista (0 o 1 filas) por si
    la deteccion de la relacion cambiara con la version del servidor.
    """
    embedded = row.get("persons")
    if isinstance(embedded, list):
        embedded = embedded[0] if embedded and isinstance(embedded[0], dict) else None
    flat = {key: value for key, value in row.items() if key != "persons"}
    if isinstance(embedded, dict):
        for key, value in embedded.items():
            flat.setdefault(key, value)
    return flat

# Marcador para "aportes.trust_tier ausente en la respuesta" (columna no migrada
# aun). pick_winner lo trata como tier desconocido (rango 0, el mas bajo), asi que
# el desempate por fetched_at / confidence_score sigue siendo determinista.
_MISSING_TRUST_TIER = ""

# Status HTTP transitorios que ameritan reintento (espeja staging_exporter).
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
_MAX_RETRIES = 4
_DEFAULT_TIMEOUT = 30.0


@dataclass(frozen=True)
class SupabaseConsolidationConfig:
    """Configuracion del adapter leida del entorno (patron #200).

    Espeja ``StagingConfig`` del exporter: HTTPS obligatorio y ``from_env``
    devuelve None (=> dry-run) si falta la config, sin abortar. El auth usa el
    par acordado en #200: ``publishable_key`` en el header ``apikey`` y
    ``consolidation_jwt`` en ``Authorization: Bearer`` (rol dedicado
    ``consolidation_job``, sin service_role). El JWT solo se LEE del entorno.
    """

    supabase_url: str
    publishable_key: str
    consolidation_jwt: str

    @classmethod
    def from_env(cls) -> "SupabaseConsolidationConfig | None":
        """Construye la config desde el entorno; None si falta o no es https.

        Lee ``SUPABASE_URL`` + ``SUPABASE_PUBLISHABLE_KEY`` (apikey) +
        ``SUPABASE_CONSOLIDATION_JWT`` (Bearer). Distingue el dry-run intencional
        (NINGUNA env seteada, dev local) de una config parcial en prod (alguna
        seteada, otra no): la primera loguea a INFO, la segunda a ERROR listando
        las faltantes. En ambos casos devuelve None (gatilla dry-run) sin abortar
        el job. NUNCA loguea el valor de la key ni del JWT.
        """
        values = {
            "SUPABASE_URL": os.getenv("SUPABASE_URL"),
            "SUPABASE_PUBLISHABLE_KEY": os.getenv("SUPABASE_PUBLISHABLE_KEY"),
            "SUPABASE_CONSOLIDATION_JWT": os.getenv("SUPABASE_CONSOLIDATION_JWT"),
        }
        present = [k for k, v in values.items() if v]
        if not present:
            log.info(
                "supabase_adapter deshabilitado: ninguna SUPABASE_* seteada "
                "(dry-run intencional)"
            )
            return None
        if len(present) < len(values):
            missing = [k for k, v in values.items() if not v]
            log.error(
                "supabase_adapter mal configurado: faltan %s; entrando en dry-run",
                missing,
            )
            return None
        base_url = str(values["SUPABASE_URL"]).rstrip("/")
        # La key/JWT y (potencialmente) PII viajan en cada request. Sobre HTTP
        # plano serian interceptables (MITM); exigir HTTPS. Config errada =>
        # dry-run, nunca enviar a un endpoint inseguro.
        if not base_url.lower().startswith("https://"):
            log.error(
                "supabase_adapter: SUPABASE_URL debe ser https:// (recibido %r); "
                "entrando en dry-run para no enviar credenciales/PII en claro",
                base_url,
            )
            return None
        return cls(
            supabase_url=base_url,
            publishable_key=str(values["SUPABASE_PUBLISHABLE_KEY"]),
            consolidation_jwt=str(values["SUPABASE_CONSOLIDATION_JWT"]),
        )


def _aporte_to_record(row: dict[str, object]) -> Record:
    """Proyecta una fila de aportes al Record que consume la logica pura.

    Mapea las columnas reales (ver ``_APORTE_FIELD_MAP``) y adjunta los campos de
    desempate que la decision del equipo pide (trust_tier / fetched_at /
    confidence_score). Esos tres NO son columnas garantizadas de aportes; si la
    respuesta no los trae, se degrada de forma segura (trust_tier vacio => rango
    0; fetched_at / confidence_score None => desempate neutro). ``row.get`` ya
    devuelve None si la columna esta ausente o es null.
    """
    record: Record = {}
    for column, key in _APORTE_FIELD_MAP.items():
        if column in row:
            record[key] = row[column]
    # Normaliza entity_type del slug de DB ("person") al nombre interno ("Person")
    # para que los Records sean consistentes con el contrato de ports.py y con el
    # FakeInMemoryAdapter, independientemente del casing que devuelva la DB.
    raw_type = record.get("entity_type")
    if isinstance(raw_type, str):
        record["entity_type"] = _SLUG_TO_ENTITY.get(raw_type, raw_type)
    # trust_tier: columna de aportes segun la decision del equipo (A=1..D=4). NO
    # existe todavia en el schema real (depende de migracion pendiente); si falta,
    # cae a _MISSING_TRUST_TIER y pick_winner lo trata como tier desconocido.
    trust_tier = row.get("trust_tier")
    record["trust_tier"] = trust_tier if trust_tier is not None else _MISSING_TRUST_TIER
    # Desempates de la decision del equipo. En el schema real fetched_at vive en
    # person_sources/raw_artifacts y confidence_score en persons/acopio_centers,
    # no en aportes; se leen de forma opcional para no romper si estan ausentes.
    record["fetched_at"] = row.get("fetched_at")
    record["confidence_score"] = row.get("confidence_score")
    return record


class SupabaseConsolidationAdapter:
    """Implementacion de `ConsolidationDataPort` sobre Supabase PostgREST.

    Cubre el flujo Event/AcopioCenter del job de #91. El camino Person (#92) tiene
    su propio adapter (`SupabasePersonDedupAdapter` en `consolidation_job`) y no se
    toca aqui.
    """

    def __init__(self, client: httpx.Client) -> None:
        self._client = client
        # Se marca en True la primera vez que la tabla de cursor falta o rechaza
        # el acceso, para no reintentar (ni loguear) en cada pagina de la corrida.
        self._cursor_unavailable = False

    @classmethod
    def from_config(
        cls, config: SupabaseConsolidationConfig
    ) -> "SupabaseConsolidationAdapter":
        """Crea el adapter con un httpx.Client propio a partir de la config."""
        client = httpx.Client(
            base_url=config.supabase_url,
            headers={
                # Patron #200: apikey = publishable key (identifica el proyecto);
                # Bearer = JWT del rol dedicado consolidation_job. NO service_role.
                "apikey": config.publishable_key,
                "Authorization": f"Bearer {config.consolidation_jwt}",
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            timeout=httpx.Timeout(_DEFAULT_TIMEOUT),
            # Ver docstring del modulo: no seguir redirects para no filtrar la key.
            follow_redirects=False,
        )
        return cls(client)

    # -- reintentos -----------------------------------------------------------

    def _request_with_retry(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json: object | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Ejecuta una request con backoff en status transitorios / errores de red.

        Reintenta en 429/5xx y en TimeoutException/NetworkError usando
        ``backoff_delay``. Devuelve la ultima response; relanza la ultima
        excepcion de transporte si se agotan los reintentos sin response.
        """
        last_exc: httpx.HTTPError | None = None
        resp: httpx.Response | None = None
        for attempt in range(1, _MAX_RETRIES + 1):
            try:
                resp = self._client.request(
                    method, path, params=params, json=json, headers=headers
                )
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                last_exc = exc
                if attempt < _MAX_RETRIES:
                    delay = backoff_delay(attempt)
                    log.warning(
                        "%s en %s %s intento %d/%d; reintento en %.1fs",
                        type(exc).__name__, method, path, attempt, _MAX_RETRIES, delay,
                    )
                    time.sleep(delay)
                continue
            if resp.status_code in _RETRYABLE_STATUS and attempt < _MAX_RETRIES:
                delay = backoff_delay(attempt)
                log.warning(
                    "HTTP %s en %s %s intento %d/%d; reintento en %.1fs",
                    resp.status_code, method, path, attempt, _MAX_RETRIES, delay,
                )
                time.sleep(delay)
                continue
            return resp
        if resp is not None:
            return resp
        assert last_exc is not None
        raise last_exc

    # -- ConsolidationDataPort ------------------------------------------------

    def fetch_aportes_page(
        self, entity_type: str, batch_size: int, cursor: tuple[str, str]
    ) -> list[Record]:
        """GET una pagina de aportes de ``entity_type`` tras ``cursor``, orden estable.

        Pagina por cursor keyset ``(created_at, id)``: filtra ``entity_type=eq.<slug>``
        y ``(created_at, id) > cursor`` (via ``or=(created_at.gt.X,and(created_at.eq.X,
        id.gt.Y))``), ordena por ``created_at.asc,id.asc`` (orden total estable =>
        pick_winner determinista) y limita a ``batch_size``. NO filtra por
        ``consolidated_at`` (columna inexistente en el schema real, ver
        docs/schema.md): el cursor es lo unico que pagina y el caller re-escanea el
        set completo desde el sentinela inicial en cada corrida. La idempotencia la
        da ``upsert_canonical`` (on_conflict=dedup_hash).

        ADR 0011 / #337: el select es SOLO de sobre (``_ENVELOPE_SELECT``) — la
        estrategia event/acopio agrupa por ``dedup_hash`` y no necesita dominio,
        asi que ``raw_json`` no se pide ni se parsea.
        """
        slug, _ = _entity_tables(entity_type)
        last_created_at, last_id = cursor
        resp = self._request_with_retry(
            "GET",
            _APORTES_PATH,
            params={
                "select": _ENVELOPE_SELECT,
                "entity_type": f"eq.{slug}",
                "or": (
                    f"(created_at.gt.{last_created_at},"
                    f"and(created_at.eq.{last_created_at},id.gt.{last_id}))"
                ),
                "order": "created_at.asc,id.asc",
                "limit": str(batch_size),
            },
        )
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, list):
            raise TypeError("respuesta de aportes debe ser una lista")
        return [_aporte_to_record(row) for row in payload if isinstance(row, dict)]

    def upsert_canonical(self, entity_type: str, record: Record) -> None:
        """POST upsert de la fila canonica del ganador (ON CONFLICT dedup_hash).

        Usa ``on_conflict=dedup_hash`` + ``Prefer: resolution=merge-duplicates``
        para el auto-merge atomico contra los indices UNIQUE de 0009
        (events_dedup_uniq / acopio_centers_dedup_uniq). ``return=minimal`` evita
        traer la fila de vuelta. Proyecta el payload SOLO sobre columnas canonicas
        reales (``_CANONICAL_COLUMNS``): nunca inventa columnas.
        """
        _, table_path = _entity_tables(entity_type)
        body = _project_canonical(entity_type, record)
        resp = self._request_with_retry(
            "POST",
            f"{table_path}?on_conflict=dedup_hash",
            json=body,
            headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
        )
        resp.raise_for_status()

    # -- Cursor durable por entity_type (option B, #93) -----------------------

    def read_cursor(self, entity_type: str) -> tuple[str, str] | None:
        """Lee la frontera ``(created_at, id)`` de ``entity_type``; None => scan completo.

        Se degrada a None (scan completo desde el sentinela, sin abortar) ante
        cualquier problema: tabla ausente (DDL pendiente, 404/406), sin permiso
        (401/403), o error de red. Espeja ``materializer._read_cursor`` para no
        repetir el incidente del 400 de ``consolidated_at``.
        """
        slug, _ = _entity_tables(entity_type)
        try:
            resp = self._request_with_retry(
                "GET",
                _CURSOR_PATH,
                params={
                    "select": "cursor_created_at,cursor_id",
                    "entity_type": f"eq.{slug}",
                    "limit": "1",
                },
            )
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            log.warning(
                "consolidacion: no se pudo leer el cursor de %s (%s); scan completo",
                slug, type(exc).__name__,
            )
            return None
        if resp.status_code in (404, 406):
            log.info(
                "consolidacion: tabla de cursor ausente (status %s); scan completo de %s "
                "(aplicar el DDL de consolidation_state del PR para el paginado incremental)",
                resp.status_code, slug,
            )
            self._cursor_unavailable = True
            return None
        if resp.status_code in (401, 403):
            log.warning(
                "consolidacion: sin permiso para leer el cursor (status %s); scan completo "
                "(%s sobre consolidation_state)",
                resp.status_code, _ROLE_HINT,
            )
            self._cursor_unavailable = True
            return None
        if resp.status_code != 200:
            log.warning(
                "consolidacion: lectura de cursor de %s status %s; scan completo",
                slug, resp.status_code,
            )
            return None
        try:
            rows = resp.json()
        except ValueError:
            return None
        if isinstance(rows, list) and rows:
            created_at = rows[0].get("cursor_created_at")
            cursor_id = rows[0].get("cursor_id")
            if isinstance(created_at, str) and created_at and cursor_id:
                return (created_at, str(cursor_id))
        return None

    def write_cursor(self, entity_type: str, created_at: str, cursor_id: str) -> bool:
        """Persiste la frontera de ``entity_type`` (upsert por PK entity_type). Best-effort.

        No es PII (timestamp + UUID de aporte). Si la tabla no existe o falta el
        permiso, lo marca y no reintenta el resto de la corrida; un fallo aqui no
        aborta el job (la proxima corrida re-escanea, idempotente aguas abajo).
        """
        if self._cursor_unavailable:
            return False
        slug, _ = _entity_tables(entity_type)
        # updated_at explicito: en un UPSERT merge-duplicates el DEFAULT solo aplica
        # al INSERT inicial; sin enviarlo, la fila UPDATE-ada conservaria el
        # updated_at viejo y no reflejaria el ultimo avance del cursor.
        payload = [{
            "entity_type": slug,
            "cursor_created_at": created_at,
            "cursor_id": cursor_id,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }]
        try:
            resp = self._request_with_retry(
                "POST",
                _CURSOR_UPSERT_PATH,
                json=payload,
                headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
            )
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            log.warning("consolidacion: POST cursor de %s error de red (%s)", slug, type(exc).__name__)
            return False
        if resp.status_code in (404, 406):
            log.info(
                "consolidacion: tabla de cursor ausente; sin paginado incremental de %s "
                "(aplicar el DDL de consolidation_state del PR)",
                slug,
            )
            self._cursor_unavailable = True
            return False
        if resp.status_code in (401, 403):
            log.warning(
                "consolidacion: sin permiso para persistir el cursor (status %s); "
                "sin paginado incremental el resto de esta corrida (%s sobre consolidation_state)",
                resp.status_code, _ROLE_HINT,
            )
            self._cursor_unavailable = True
            return False
        if resp.status_code not in (200, 201, 204):
            log.warning("consolidacion: no se pudo persistir el cursor de %s (status %s)", slug, resp.status_code)
            return False
        return True

    # -- Person: candidatos por block keys para el scorer (#92) ---------------

    def fetch_person_candidates(
        self,
        block_keys: list[str],
    ) -> list[Record]:
        """GET aportes de tipo person cuyo block_keys solapa con los dados.

        Filtra entity_type='person' y block_keys contiene al menos una de las
        claves dadas (OR sobre cs PostgREST). NO filtra por ``consolidated_at``
        (columna inexistente en el schema real): el dedup DEBE ver todos los
        aportes del bloque, incluidos los ya procesados en corridas previas.
        Si block_keys esta vacio devuelve lista vacia sin red.

        block_keys es jsonb (array de strings). PostgREST requiere sintaxis de
        array JSON para el operador de contencion (@>): cs.["clave"]. La forma
        cs.{clave} es para arrays de Postgres y produce JSON invalido contra jsonb.

        ADR 0011 / #337: el dominio viene solo del embed del proxy tipado
        (``PERSON_EMBED_SELECT``), nunca de ``raw_json``. Los campos tipados se
        aplanan al nivel superior del Record (asi los consume el scoring).
        """
        if not block_keys:
            return []
        cs_clauses = ",".join(f'block_keys.cs.["{key}"]' for key in block_keys)
        resp = self._request_with_retry(
            "GET",
            _APORTES_PATH,
            params={
                "select": PERSON_EMBED_SELECT,
                "entity_type": "eq.person",
                "or": f"({cs_clauses})",
            },
        )
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, list):
            raise TypeError("respuesta de aportes debe ser una lista")
        records: list[Record] = []
        for row in payload:
            if not isinstance(row, dict):
                continue
            flat = flatten_person_embed(row)
            record = _aporte_to_record(flat)
            # El scoring de person lee los campos tipados y block_keys como claves
            # de primer nivel; _aporte_to_record solo mapea el sobre.
            for key in ("block_keys", *PERSON_PROXY_COLUMNS):
                if key in flat:
                    record[key] = flat[key]
            records.append(record)
        return records

    # -- ciclo de vida --------------------------------------------------------

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "SupabaseConsolidationAdapter":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def _entity_tables(entity_type: str) -> tuple[str, str]:
    """(slug, table_path) para ``entity_type``; ValueError si no es auto-merge."""
    tables = _ENTITY_TABLES.get(entity_type)
    if tables is None:
        raise ValueError(
            f"entity_type {entity_type!r} no soportado por el adapter de "
            f"auto-merge; permitidos: {sorted(_ENTITY_TABLES)}"
        )
    return tables


def _project_canonical(entity_type: str, record: Record) -> dict[str, object]:
    """Proyecta el canonical del ganador sobre columnas reales + dedup_hash.

    Copia SOLO las claves que son columnas canonicas reales de la tabla destino
    (``_CANONICAL_COLUMNS``) y fuerza ``dedup_hash`` (el on_conflict). Descarta la
    metadata interna del job (dedup_version, winner_aporte_id) que NO son columnas
    del backend. Falla si el ganador no trae dedup_hash: sin el, el upsert atomico
    no puede deduplicar.
    """
    allowed = _CANONICAL_COLUMNS[entity_type]
    dedup_hash = record.get("dedup_hash")
    if not isinstance(dedup_hash, str) or not dedup_hash:
        raise ValueError("upsert_canonical requiere un dedup_hash no vacio")
    body: dict[str, object] = {
        key: value for key, value in record.items() if key in allowed
    }
    body["dedup_hash"] = dedup_hash
    return body
