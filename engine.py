"""PostgreSQL TOAST experiment. All relations exist only in this connection's pg_temp."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import hashlib
import platform
import random
from statistics import median
from time import perf_counter_ns
from typing import Any

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.types.json import Jsonb
import zstandard as zstd

if __package__:
    from . import datasets
else:
    import datasets


TABLE = "pg_temp.volkov_toast_trial"
MIN_PG = 140000
OPERATIONS = ("insert", "index", "range", "scan", "update")
TYPES = {"TEXT": "text", "JSONB": "jsonb", "BYTEA": "bytea"}
BATCH_ROWS = 256
DEFAULT_REPEATS = 10
MAX_SOURCE_BYTES = 128 * 1024**2
CONNECT_MESSAGE = "PostgreSQL недоступен. Проверьте запуск сервера и параметры подключения."
TEMP_MESSAGE = "PostgreSQL отвечает, но временная таблица недоступна. Проверьте права TEMP."
ZSTD_TIME_REASON = {"native": "Не измеряется отдельно внутри PostgreSQL.", "external": "Не применяется."}
VALUE_SIZE_DESCRIPTION = ("Сумма pg_column_size(payload) по сохранённым значениям. Это размер представления "
                          "отдельных значений по правилам PostgreSQL, а не размер строк, страниц, "
                          "индексов или только потока кодека; семантика заголовков зависит от хранения.")
PHYSICAL_DESCRIPTION = ("pg_total_relation_size: главная таблица со вспомогательными forks, TOAST "
                        "с его индексом, и индексы главной таблицы. Снимок после INSERT, до UPDATE.")
SCOPE = ("Временные таблицы ON COMMIT PRESERVE ROWS. Измеряется подтверждение COMMIT и время "
         "на стороне клиента; содержимое TEMP не пишет обычный WAL и не имитирует долговечную "
         "запись постоянной таблицы. Чтение после записи без принудительного сброса кэша. "
         "Автоподготовка запросов выключена: тип payload меняется между временными таблицами. "
         "EXPLAIN ANALYZE BUFFERS выполняется отдельно, его времена не входят в медианы.")
Progress = Callable[[int, int, str, str, str], None]


class ExperimentError(RuntimeError):
    """Credential-free errors suitable for the application."""


@dataclass(frozen=True, slots=True)
class _Mode:
    id: str
    strategy: str
    codec: str | None
    level: int | None = None


MODES = (_Mode("external", "EXTERNAL", None), _Mode("pglz", "EXTENDED", "PGLZ"),
         _Mode("lz4", "EXTENDED", "LZ4"), *(_Mode(f"zstd-{n}", "EXTERNAL", "ZSTD", n)
                                             for n in range(1, 23)))


def _connect(dsn):
    if not isinstance(dsn, str) or not dsn.strip():
        raise ExperimentError(CONNECT_MESSAGE)
    conn = None
    try:
        opts = conninfo_to_dict(dsn)
        if opts.get("application_name") is None:
            opts["application_name"] = "volkov-toast-study"
        opts["connect_timeout"] = 4
        conn = psycopg.connect(**opts, autocommit=True, prepare_threshold=None)
        conn.execute("SET search_path = pg_catalog, pg_temp")
        conn.execute("SET jit = off")
        conn.execute("SET max_parallel_workers_per_gather = 0")
        return conn
    except (psycopg.Error, ValueError, TypeError, OSError):
        if conn is not None:
            conn.close()
        raise ExperimentError(CONNECT_MESSAGE) from None


def _levels():
    sample = b"sample for the real Zstandard codec capability check" * 32
    levels = []
    for level in range(1, 23):
        try:
            data = zstd.ZstdCompressor(level=level, write_checksum=True).compress(sample)
            if zstd.ZstdDecompressor().decompress(data, allow_extra_data=False) == sample:
                levels.append(level)
        except (zstd.ZstdError, ValueError):
            pass
    return levels


def _check_server(conn):
    version, version_num, block_size, temp_buffers, shared_buffers, fsync, sync_commit, encoding = conn.execute(
        "SELECT current_setting('server_version'), current_setting('server_version_num')::integer, "
        "current_setting('block_size')::integer, current_setting('temp_buffers'), "
        "current_setting('shared_buffers'), current_setting('fsync'), "
        "current_setting('synchronous_commit'), current_setting('server_encoding')"
    ).fetchone()
    result = {"ready": False, "pg_version": version, "pg_version_num": version_num, "block_size": block_size,
              "lz4": False, "lz4_status": "unverified", "zstd_levels": [], "zstd_22": False, "temp_buffers": temp_buffers,
              "shared_buffers": shared_buffers, "fsync": fsync, "synchronous_commit": sync_commit,
              "server_encoding": encoding, "message": None}
    if version_num < MIN_PG:
        return result | {"message": "Для проверки встроенных кодеков нужен PostgreSQL 14 или новее."}
    try:
        with conn.transaction():
            conn.execute("CREATE TEMP TABLE volkov_capability (payload bytea) ON COMMIT DROP")
    except psycopg.Error:
        return result | {"message": TEMP_MESSAGE if not conn.broken else CONNECT_MESSAGE}
    check = None
    at_codec = False
    try:
        with conn.transaction():
            conn.execute("CREATE TEMP TABLE volkov_capability (payload bytea) ON COMMIT DROP")
            conn.execute("ALTER TABLE pg_temp.volkov_capability ALTER COLUMN payload SET STORAGE EXTENDED")
            at_codec = True
            conn.execute("ALTER TABLE pg_temp.volkov_capability ALTER COLUMN payload SET COMPRESSION lz4")
            at_codec = False
            conn.execute("INSERT INTO pg_temp.volkov_capability VALUES (%b)", (b"capability-check/" * 4096,))
            check = conn.execute("SELECT pg_column_compression(payload) FROM pg_temp.volkov_capability").fetchone()
        status = "available" if check == ("lz4",) else "unverified"
    except psycopg.Error as error:
        if conn.broken:
            return result | {"message": CONNECT_MESSAGE}
        status = "unsupported" if at_codec and error.sqlstate == "0A000" else "unverified"
    levels = _levels()
    return result | {"ready": True, "lz4": status == "available", "lz4_status": status, "zstd_levels": levels,
                     "zstd_22": 22 in levels,
                     "message": "PostgreSQL готов к эксперименту."}


def probe(dsn) -> dict:
    """Check real TEMP, LZ4, and all 22 requested ZSTD levels without retaining data."""
    try:
        with _connect(dsn) as conn:
            return _check_server(conn)
    except (ExperimentError, psycopg.Error, OSError):
        return {"ready": False, "pg_version": None, "pg_version_num": None, "block_size": None,
                "lz4": False, "lz4_status": "unverified", "zstd_levels": [], "zstd_22": False, "message": CONNECT_MESSAGE}


def _create(conn, mode, native_type):
    payload_type = "bytea" if mode.codec == "ZSTD" else TYPES[native_type]
    conn.execute(f"CREATE TEMP TABLE volkov_toast_trial (id integer PRIMARY KEY, payload {payload_type} NOT NULL) "
                 "ON COMMIT PRESERVE ROWS")
    conn.execute(f"ALTER TABLE {TABLE} ALTER COLUMN payload SET STORAGE {mode.strategy}")
    if mode.codec in ("PGLZ", "LZ4"):
        conn.execute(f"ALTER TABLE {TABLE} ALTER COLUMN payload SET COMPRESSION {mode.codec.lower()}")
    attrs = conn.execute(
        "SELECT attstorage::text, attcompression::text, format_type(atttypid, atttypmod) FROM pg_attribute "
        "WHERE attrelid = 'pg_temp.volkov_toast_trial'::regclass AND attname = 'payload'"
    ).fetchone()
    expected = ("x" if mode.strategy == "EXTENDED" else "e", {"PGLZ": "p", "LZ4": "l"}.get(mode.codec, ""),
                payload_type)
    if attrs != expected:
        raise ExperimentError("PostgreSQL не подтвердил тип и конфигурацию временного столбца.")
    return payload_type, {"attstorage": attrs[0], "attcompression": attrs[1], "stored_type": attrs[2]}


def _physical(conn, mode, rows, out_line):
    total, table, toast, indexes = conn.execute(
        "SELECT pg_total_relation_size(oid), pg_table_size(oid), "
        "CASE WHEN reltoastrelid = 0 THEN 0 ELSE pg_total_relation_size(reltoastrelid) END, pg_indexes_size(oid) "
        "FROM pg_class WHERE oid = 'pg_temp.volkov_toast_trial'::regclass"
    ).fetchone()
    if not total or total != table + indexes or table < toast:
        raise ExperimentError("Разложение физического размера PostgreSQL не сошлось.")
    methods, stored = {}, 0
    for method, count, size in conn.execute(
        f"SELECT coalesce(pg_column_compression(payload), 'none'), count(*), sum(pg_column_size(payload)) "
        f"FROM {TABLE} GROUP BY 1"
    ).fetchall():
        methods[method] = count
        stored += size
    allowed = {"none", mode.codec.lower()} if mode.codec in ("PGLZ", "LZ4") else {"none"}
    if sum(methods.values()) != rows or not set(methods) <= allowed:
        raise ExperimentError("В PostgreSQL обнаружена неожиданная конфигурация сжатия.")
    external_rows = conn.execute(f"SELECT count(pg_column_toast_chunk_id(payload)) FROM {TABLE}").fetchone()[0] if out_line else None
    if external_rows is not None and not 0 <= external_rows <= rows:
        raise ExperimentError("Не подтверждено число вынесенных значений TOAST.")
    return {"total_bytes": total, "heap_bytes": table - toast, "toast_bytes": toast, "index_bytes": indexes,
            "stored_bytes": stored}, methods, external_rows


def _ms(ns):
    return ns / 1_000_000


def _write_sql(payload_type, operation):
    source = f"unnest(%b::integer[], %b::{payload_type}[]) AS src(id, payload)"
    if operation == "insert":
        return f"INSERT INTO {TABLE} (id, payload) SELECT src.id, src.payload FROM {source}"
    return f"UPDATE {TABLE} AS t SET payload = src.payload FROM {source} WHERE t.id = src.id"


def _batches(ids, values, payload_type):
    for offset in range(0, len(ids), BATCH_ROWS):
        end = offset + BATCH_ROWS
        items = list(values[offset:end])
        if payload_type == "jsonb":
            items = [Jsonb(item) for item in items]
        yield list(ids[offset:end]), items


def _decode(codec, frame, expected_length):
    try:
        if zstd.frame_content_size(frame) != expected_length:
            raise ExperimentError("Размер восстановленного значения не совпадает с исходным.")
        return codec.decompress(frame, max_output_size=expected_length, allow_extra_data=False)
    except (zstd.ZstdError, ValueError, TypeError):
        raise ExperimentError("Не удалось подтвердить восстановление кадра ZSTD.") from None


def _plan_settings(conn, indexed):
    conn.execute(f"SET enable_seqscan = {'off' if indexed else 'on'}")
    conn.execute(f"SET enable_indexscan = {'on' if indexed else 'off'}")
    conn.execute(f"SET enable_indexonlyscan = {'on' if indexed else 'off'}")
    conn.execute("SET enable_bitmapscan = off")


def _select_query(operation, ids):
    if operation == "index":
        return f"SELECT id, payload FROM {TABLE} WHERE id = %b", [ids[0]]
    if operation == "range":
        return f"SELECT id, payload FROM {TABLE} WHERE id BETWEEN %b AND %b", [ids[0], ids[-1]]
    if operation == "scan":
        return f"SELECT id, payload FROM {TABLE}", []
    return f"SELECT id, payload FROM {TABLE} WHERE id = ANY(%b::integer[])", [list(ids)]


def _nodes(plan):
    yield plan
    for child in plan.get("Plans", []):
        yield from _nodes(child)


def _explain(conn, query, args):
    # Separate execution. Plans do not contain the measured values: conditions filter keys only.
    raw = conn.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + query, args).fetchone()[0][0]
    interesting = {"Node Type", "Relation Name", "Index Name", "Actual Rows", "Actual Loops"}
    compact = []
    for item in _nodes(raw["Plan"]):
        compact.append({k: v for k, v in item.items() if k in interesting or k.endswith(" Blocks")})
    return {"planning_ms": raw.get("Planning Time"), "server_ms": raw["Execution Time"], "nodes": compact}


def _check_plan(operation, plan):
    hits = {n["Node Type"] for n in plan["nodes"] if n.get("Relation Name") == "volkov_toast_trial"}
    if operation in ("index", "range") and "Index Scan" not in hits:
        raise ExperimentError("План не подтвердил индексное чтение с получением payload.")
    if operation == "scan" and "Seq Scan" not in hits:
        raise ExperimentError("План не подтвердил последовательное чтение таблицы.")


def _update_hash(serialized):
    h = hashlib.sha256()
    for i, value in serialized:
        h.update(i.to_bytes(4, "big"))
        h.update(len(value).to_bytes(4, "big"))
        h.update(value)
    return h.hexdigest()


def _verify(fetched, ids, originals, typed, logical_type, replacements=None, replacement_bytes=None):
    if len(fetched) != len(ids):
        raise ExperimentError("Получено неправильное количество значений.")
    by_id = dict(fetched)
    if len(by_id) != len(ids):
        raise ExperimentError("Получены повторяющиеся ключи.")
    result = []
    for i in ids:
        if i not in by_id:
            raise ExperimentError("PostgreSQL не вернул часть запрошенных ключей.")
        actual = by_id[i]
        expected = replacements.get(i, typed[i - 1]) if replacements else typed[i - 1]
        expected_bytes = replacement_bytes.get(i, originals[i - 1]) if replacement_bytes else originals[i - 1]
        if type(actual) is not type(expected) or actual != expected:
            raise ExperimentError("Тип или содержимое восстановленного значения не совпадает с исходным.")
        canonical = datasets.canonical(actual, logical_type)
        if canonical != expected_bytes:
            raise ExperimentError("Канонические байты восстановленного значения не совпадают.")
        result.append(canonical)
    return result


def _timed_write(conn, payload_type, operation, ids, values, serialized, compressor):
    # BEGIN is setup. SQL wall time includes driver marshalling, send and command acknowledgement,
    # but does not include client compression or the separately acknowledged COMMIT.
    conn.execute("BEGIN")
    try:
        start = perf_counter_ns()
        encoded = None
        if compressor is not None:
            before_encode = perf_counter_ns()
            payload = tuple(compressor.compress(data) for data in serialized)
            encoded = _ms(perf_counter_ns() - before_encode)
        else:
            payload = values
        sql_start = perf_counter_ns()
        affected = 0
        query = _write_sql(payload_type, operation)
        for args in _batches(ids, payload, payload_type):
            affected += conn.execute(query, args).rowcount
        sql_end = perf_counter_ns()
        if affected != len(ids):
            raise ExperimentError("Количество изменённых строк PostgreSQL не совпадает с ожидаемым.")
        commit_start = perf_counter_ns()
        conn.execute("COMMIT")
        end = perf_counter_ns()
    except BaseException:
        if not (conn.closed or conn.broken):
            conn.execute("ROLLBACK")
        raise
    trace = {"db_ms": _ms(sql_end - sql_start), "commit_ms": _ms(end - commit_start), "encode_ms": encoded,
             "decode_ms": None, "restore_ms": None, "total_ms": _ms(end - start)}
    return trace, sum(map(len, payload)) if compressor is not None else None


def _timed_select(conn, operation, ids, original_bytes, logical_type, decompressor, replacement_bytes=None):
    statement, args = _select_query(operation, ids)
    start = perf_counter_ns()
    fetched = conn.execute(statement, args, binary=True).fetchall()
    middle = perf_counter_ns()
    decode = restore = None
    if decompressor is not None:
        restored = []
        for i, frame in fetched:
            if not isinstance(i, int) or not 1 <= i <= len(original_bytes):
                raise ExperimentError("PostgreSQL вернул неверный ключ.")
            source = replacement_bytes.get(i, original_bytes[i - 1]) if replacement_bytes else original_bytes[i - 1]
            restored.append((i, _decode(decompressor, frame, len(source))))
        decoded_at = perf_counter_ns()
        fetched = [(i, datasets.deserialize(payload, logical_type)) for i, payload in restored]
        end = perf_counter_ns()
        decode, restore = _ms(decoded_at - middle), _ms(end - decoded_at)
    else:
        end = middle
    return {"db_ms": _ms(middle - start), "commit_ms": None, "encode_ms": None, "decode_ms": decode,
            "restore_ms": restore, "total_ms": _ms(end - start)}, fetched


def _contexts(mode):
    if mode.codec == "ZSTD":
        return zstd.ZstdCompressor(level=mode.level, write_checksum=True), zstd.ZstdDecompressor()
    return None, None


def _drop(conn):
    if not (conn.closed or conn.broken):
        conn.execute(f"DROP TABLE IF EXISTS {TABLE}")


def _trial(conn, mode, d, ids, selections, exact_out, tick):
    source_type = d.data_type
    comp, decomp = _contexts(mode)
    updates = dict(d.updates)
    updates_bytes = dict(d.updates_serialized)
    update_ids = tuple(updates)
    update_values = tuple(updates.values())
    update_serialized = tuple(updates_bytes.values())
    timings = {}
    try:
        payload_type, attrs = _create(conn, mode, source_type)
        tick("insert")
        timings["insert"], frames = _timed_write(conn, payload_type, "insert", ids, d.values, d.serialized, comp)
        tick("insert", True)
        # Index-oriented scans are forced only for the two key lookup workloads. The diagnostic
        # SQL later confirms that these settings really produced index scans on the timed shape.
        _plan_settings(conn, True)
        checks = {}
        for operation, keys in zip(("index", "range", "scan"), (*selections, ids)):
            if operation == "scan":
                _plan_settings(conn, False)
            tick(operation)
            timings[operation], fetched = _timed_select(conn, operation, keys, d.serialized, source_type, decomp)
            checks[operation] = _verify(fetched, keys, d.serialized, d.values, source_type)
            del fetched
            tick(operation, True)
        inserted_hash = datasets.sha256_values(checks.pop("scan"))
        if inserted_hash != d.sha256:
            raise ExperimentError("Проверка SHA-256 исходных данных после INSERT не прошла.")
        storage, methods, out_of_line = _physical(conn, mode, len(ids), exact_out)
        _plan_settings(conn, True)
        conn.execute("SET enable_seqscan = on")  # normal planner for the UPDATE join
        tick("update")
        timings["update"], update_frames = _timed_write(conn, payload_type, "update", update_ids, update_values,
                                                       update_serialized, comp)
        _plan_settings(conn, False)
        _, updated = _timed_select(conn, "scan", ids, d.serialized, source_type, decomp, updates_bytes)
        canonical = _verify(updated, ids, d.serialized, d.values, source_type, updates, updates_bytes)
        updated_hash = datasets.sha256_values(canonical)
        subset_hash = _update_hash((i, canonical[i - 1]) for i in update_ids)
        if updated_hash != d.updated_sha256 or subset_hash != d.update_sha256:
            raise ExperimentError("Проверка SHA-256 данных после UPDATE не прошла.")
        tick("update", True)
        verification = attrs | {"actual_methods": methods, "out_of_line_rows": out_of_line,
                                "native_compressed_rows": sum(n for k, n in methods.items() if k != "none"),
                                "rows_verified": len(ids), "updated_rows": len(update_ids),
                                "sha256_input": d.sha256, "sha256_readback": inserted_hash,
                                "sha256_expected_updated": d.updated_sha256, "sha256_readback_updated": updated_hash,
                                "sha256_updated_subset": subset_hash, "logical_type": source_type,
                                "typed_values_equal": True, "canonical_bytes_equal": True}
        return storage | {"frame_bytes": frames, "update_frame_bytes": update_frames, "operations": timings,
                          "verification": verification}
    finally:
        _drop(conn)


def _diagnostics(conn, mode, d, ids, selections):
    """Use a separate fresh table; plan wall time never enters the main samples."""
    comp, _ = _contexts(mode)
    try:
        payload_type, _ = _create(conn, mode, d.data_type)
        values = tuple(comp.compress(p) for p in d.serialized) if comp is not None else d.values
        plans = {}
        batches = iter(_batches(ids, values, payload_type))
        first = next(batches)
        sql = _write_sql(payload_type, "insert")
        plans["insert"] = _explain(conn, sql, list(first)) | {"batch_rows": len(first[0])}
        for args in batches:
            conn.execute(sql, args)
        del values
        _plan_settings(conn, True)
        for operation, keys in zip(("index", "range", "scan"), (*selections, ids)):
            if operation == "scan":
                _plan_settings(conn, False)
            query, args = _select_query(operation, keys)
            plan = _explain(conn, query, args)
            _check_plan(operation, plan)
            plans[operation] = plan
        _plan_settings(conn, True)
        conn.execute("SET enable_seqscan = on")
        new = tuple(comp.compress(p) for _, p in d.updates_serialized) if comp is not None else tuple(v for _, v in d.updates)
        first = next(iter(_batches(tuple(i for i, _ in d.updates), new, payload_type)))
        plans["update"] = _explain(conn, _write_sql(payload_type, "update"), list(first)) | {"batch_rows": len(first[0])}
        return plans
    finally:
        _drop(conn)


def _normalize(params):
    if not isinstance(params, Mapping) or not set(params) <= {"rows", "value_bytes", "data_type", "repeat_pct", "seed", "repeats"}:
        raise ValueError("Укажите параметры опыта без неизвестных полей.")
    p = {"rows": 1000, "value_bytes": 1024, "data_type": "BYTEA", "repeat_pct": 50,
         "seed": 42, "repeats": DEFAULT_REPEATS} | dict(params)
    datasets.validate(p)
    return p


_TIMES = ("db_ms", "commit_ms", "encode_ms", "decode_ms", "restore_ms", "total_ms")
_SIZES = ("stored_bytes", "total_bytes", "heap_bytes", "toast_bytes", "index_bytes", "frame_bytes", "update_frame_bytes")


def _empty_row(mode, logical):
    return {"id": mode.id, "strategy": mode.strategy, "codec": mode.codec, "level": mode.level,
            "status": "unavailable", "reason": None, "logical_bytes": logical, **dict.fromkeys(_SIZES),
            "ratio": None, "saving_pct": None, "physical_ratio": None, "physical_saving_pct": None,
            "frame_ratio": None, "frame_saving_pct": None, "operations": {op: dict.fromkeys(_TIMES) for op in OPERATIONS},
            "codec_time_reason": ZSTD_TIME_REASON.get("external" if mode.codec is None else "native") if mode.codec != "ZSTD" else None,
            "verification": None, "plans": None}


def _reduce(base, samples, plans):
    sample = sorted(samples, key=lambda a: a["total_bytes"])[(len(samples) - 1) // 2]
    medians = {}
    for operation in OPERATIONS:
        medians[operation] = {field: median(row["operations"][operation][field] for row in samples)
                              if sample["operations"][operation][field] is not None else None for field in _TIMES}
    logical = base["logical_bytes"]
    stored, frames = sample["stored_bytes"], sample["frame_bytes"]
    return base | {k: sample[k] for k in _SIZES} | {
        "status": "ok", "operations": medians, "verification": sample["verification"], "plans": plans,
        "ratio": logical / stored, "saving_pct": 100 * (1 - stored / logical),
        "frame_ratio": logical / frames if frames else None,
        "frame_saving_pct": 100 * (1 - frames / logical) if frames else None,
    }


def run_experiment(params, dsn, progress: Progress | None = None) -> dict:
    """Run 25 configurations on one seed-locked dataset and return observations, not estimates."""
    p = _normalize(params)
    ids = range(1, p["rows"] + 1)
    repeats = p["repeats"]
    completed = 0
    total = len(MODES) * (repeats * len(OPERATIONS) + 1)
    current_mode = ""

    def emit(operation, message):
        if progress is not None:
            progress(completed, total, current_mode, operation, message)

    def tick(operation, done=False):
        nonlocal completed
        if done:
            completed += 1
        emit(operation, f"Повтор {trial_no}/{repeats}")

    emit("connect", "Подключение и проверка кодеков")
    try:
        with _connect(dsn) as conn:
            environment = _check_server(conn)
            if not environment["ready"]:
                raise ExperimentError(environment["message"])
            out_line = conn.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
                "WHERE n.nspname='pg_catalog' AND p.proname='pg_column_toast_chunk_id' AND p.pronargs=1)"
            ).fetchone()[0]
            emit("generate", "Генерация общего исходного набора")
            d = datasets.generate(p)
            errors = {}
            for m in MODES:
                if m.codec == "LZ4" and not environment["lz4"]:
                    errors[m.id] = ("unavailable", "LZ4 не поддерживается." if environment["lz4_status"] == "unsupported"
                                    else "Не удалось подтвердить работу LZ4.")
                if m.codec == "ZSTD" and m.level not in environment["zstd_levels"]:
                    errors[m.id] = ("unavailable", "Уровень не прошёл реальную проверку ZSTD.")
            raw = {m.id: [] for m in MODES}
            ordering = random.Random(p["seed"] ^ 0xD39AA7C1)
            query_rng = random.Random(p["seed"] ^ 0x7ACE91D5)
            range_rows = min(64, max(2, len(ids) // 10))
            selections = None
            for trial_no in range(1, repeats + 1):
                ordered = list(MODES)
                ordering.shuffle(ordered)
                begin = query_rng.randint(1, len(ids) - range_rows + 1)
                selections = ((query_rng.randint(1, len(ids)),), range(begin, begin + range_rows))
                for order, mode in enumerate(ordered, 1):
                    current_mode = mode.id
                    if mode.id in errors:
                        completed += len(OPERATIONS)
                        emit("skipped", errors[mode.id][1])
                        continue
                    previous = completed
                    try:
                        measured = _trial(conn, mode, d, ids, selections, out_line, tick)
                    except psycopg.Error:
                        if conn.broken or conn.closed:
                            raise ExperimentError(CONNECT_MESSAGE) from None
                        errors[mode.id] = ("error", "PostgreSQL не выполнил операцию для этой конфигурации.")
                    except (zstd.ZstdError, ExperimentError, TypeError, ValueError) as error:
                        errors[mode.id] = ("error", str(error) if isinstance(error, ExperimentError)
                                           else "Не удалось обработать или проверить данные этого режима.")
                    else:
                        raw[mode.id].append({"repeat": trial_no, "order": order, "index_id": selections[0][0],
                                             "range_from": selections[1][0], "range_to": selections[1][-1], **measured})
                    if mode.id in errors:
                        completed = previous + len(OPERATIONS)
                        emit("error", errors[mode.id][1])
            rows = []
            for mode in MODES:
                current_mode = mode.id
                base = _empty_row(mode, d.logical_bytes)
                emit("plans", "Отдельная проверка планов SQL")
                if mode.id not in errors:
                    try:
                        plans = _diagnostics(conn, mode, d, ids, selections)
                    except psycopg.Error:
                        if conn.broken or conn.closed:
                            raise ExperimentError(CONNECT_MESSAGE) from None
                        errors[mode.id] = ("error", "Не удалось подтвердить планы SQL для этого режима.")
                    except (zstd.ZstdError, ExperimentError) as error:
                        errors[mode.id] = ("error", str(error) if isinstance(error, ExperimentError)
                                           else "Не удалось проверить план для ZSTD.")
                if mode.id in errors:
                    status, reason = errors[mode.id]
                    rows.append(base | {"status": status, "reason": reason})
                else:
                    rows.append(_reduce(base, raw[mode.id], plans))
                completed += 1
                emit("plans", "Диагностика завершена")
    except psycopg.Error:
        raise ExperimentError(CONNECT_MESSAGE) from None
    if not any(row["status"] == "ok" for row in rows):
        raise ExperimentError("Ни одна конфигурация не прошла измерения и проверку на PostgreSQL.")
    baseline = rows[0]["total_bytes"]
    if baseline:
        for row in rows:
            if row["status"] == "ok":
                row["physical_ratio"] = baseline / row["total_bytes"]
                row["physical_saving_pct"] = 100 * (1 - row["total_bytes"] / baseline)
    current_mode = ""
    emit("done", "Измерения завершены")
    return {"params": p, "environment": environment | {
        "os": platform.platform(), "python": platform.python_version(), "zstd_version": ".".join(map(str, zstd.ZSTD_VERSION)),
        "zstandard_python_version": zstd.__version__, "range_rows": range_rows, "update_rows": len(d.updates),
        "out_of_line_available": out_line, "timing_scope": SCOPE, "value_size_method": VALUE_SIZE_DESCRIPTION,
        "physical_size_method": PHYSICAL_DESCRIPTION, "diagnostic_batch_rows": BATCH_ROWS,
    }, "logical_bytes": d.logical_bytes, "rows": rows, "raw": raw}
