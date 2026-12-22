"""Loopback-only interface for the current VOLKOV TOAST experiment."""
from __future__ import annotations

import argparse
import csv
import getpass
import importlib.metadata
import io
import ipaddress
import json
import os
import re
import sys
import threading
import warnings
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

from history import HistoryStore, SAVE_WARNING, history_dir

ROOT = Path(__file__).resolve().parent
HOST = "127.0.0.1"
MIB = 1024**2
LIMITS = {
    "rows_min": 100, "rows_max": 100_000, "value_bytes_min": 128, "value_bytes_max": 65_536,
    "repeats_min": 1, "repeats_max": 10, "max_logical_bytes": 128 * MIB,
    "warning_logical_bytes": 64 * MIB,
}
DEFAULTS = {"rows": 1000, "value_bytes": 2048, "data_type": "TEXT",
            "repeat_pct": 75, "seed": 20261217, "repeats": 10}
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}
POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; object-src 'none'; frame-ancestors 'none'"
)
RUN_ROUTE = re.compile(r"/api/run/([0-9a-f]{32})(/csv)?\Z")
HISTORY_ROUTE = re.compile(r"/api/history/([a-z0-9][a-z0-9-]{0,79})(/csv)?\Z")
PRIVATE_KEYS = {
    "dsn", "conninfo", "connection_string", "database_url", "password", "passwd", "sslpassword",
    "pgpassword", "passfile", "pgpassfile", "connection_options", "credentials",
}
PRIVATE_ENV = ("TOAST_LAB_DSN", "TOAST_DSN", "PGPASSWORD", "PGPASSFILE", "PGSSLPASSWORD")
PHRASES = {
    "checking": "Проверяем подключение к локальному PostgreSQL…",
    "offline": "Локальный PostgreSQL не отвечает. Запустите его и нажмите «Проверить снова».",
    "authentication": "Вход в PostgreSQL не прошёл. Введите пароль скрыто в консоли запуска, затем проверьте состояние.",
    "not_ready": "Подключение не подтверждено. Проверьте порт, имя роли, имя базы и право TEMP.",
    "ready": "PostgreSQL готов к эксперименту.",
}
RUN_ERROR = "Эксперимент не завершился. Проверьте подключение и право TEMP, затем запустите снова."
OP_NAMES = ("insert", "index", "range", "scan", "update")
TIME_FIELDS = ("db_ms", "commit_ms", "encode_ms", "decode_ms", "restore_ms", "total_ms")
ROW_FIELDS = (
    "id", "strategy", "codec", "level", "status", "reason",
    "logical_bytes", "stored_bytes", "total_bytes", "heap_bytes", "toast_bytes", "index_bytes",
    "ratio", "saving_pct", "physical_ratio", "physical_saving_pct", "frame_bytes", "update_frame_bytes",
    "frame_ratio", "frame_saving_pct", "codec_time_reason",
)


def params_from_json(obj):
    if type(obj) is not dict:
        raise ValueError("Нужен JSON-объект с настройками эксперимента.")
    if not obj.keys() <= DEFAULTS.keys():
        raise ValueError("Переданы неизвестные параметры.")
    p = DEFAULTS | obj
    for field, low, high, label in (
        ("rows", LIMITS["rows_min"], LIMITS["rows_max"], "Количество записей"),
        ("value_bytes", LIMITS["value_bytes_min"], LIMITS["value_bytes_max"], "Размер одного значения, байт"),
        ("repeat_pct", 0, 100, "Повторяемость, %"),
        ("seed", 0, 2**32-1, "Seed"),
        ("repeats", LIMITS["repeats_min"], LIMITS["repeats_max"], "Количество повторов"),
    ):
        if type(p[field]) is not int or not low <= p[field] <= high:
            raise ValueError(f"{label}: целое число от {low} до {high}.")
    if type(p["data_type"]) is not str or p["data_type"] not in ("TEXT", "JSONB", "BYTEA"):
        raise ValueError("Тип данных: TEXT, JSONB или BYTEA.")
    if p["rows"] * p["value_bytes"] > LIMITS["max_logical_bytes"]:
        raise ValueError("Исходный набор не должен превышать 128 МиБ. Сократите число записей или размер значения.")
    return p


def no_duplicate_keys(pairs):
    values = {}
    for key, value in pairs:
        if key in values:
            raise ValueError
        values[key] = value
    return values


def reject_constant(_):
    raise ValueError


def redact(text, secrets):
    text = re.sub(r"(?i)\bpostgres(?:ql)?://[^\s]+", "[подключение скрыто]", text)
    text = re.sub(r"(?i)\b(?:sslpassword|password|passfile)\s*=\s*(?:'[^']*'|\S+)", "[параметр скрыт]", text)
    for s in secrets:
        if not s:
            continue
        if len(s) >= 3:
            text = text.replace(s, "[скрыто]")
        else:
            text = re.sub(r"(?<!\w)" + re.escape(s) + r"(?!\w)", "[скрыто]", text)
    return text


def public_tree(value, secrets):
    if isinstance(value, dict):
        return {key: public_tree(item, secrets) for key, item in value.items()
                if isinstance(key, str) and key.lower() not in PRIVATE_KEYS
                and not (any(key == s or (len(s) >= 3 and s in key) for s in secrets))}
    if isinstance(value, (list, tuple)):
        return [public_tree(item, secrets) for item in value]
    if isinstance(value, str):
        return redact(value, secrets)
    return value


def pg_version(value):
    if type(value) is int and value >= 10000:
        value = f"{value//10000}.{value%10000}" if value >= 100000 else f"{value//10000}.{value//100%100}.{value%100}"
    if type(value) is str:
        match = re.match(r"\s*(?:PostgreSQL\s+)?([0-9]{1,3}(?:\.[0-9]{1,6}){0,2})(?!\d)", value)
        return match[1] if match else None
    return None


def health_view(state, *, raw=None, console=False, message=None):
    raw = raw if type(raw) is dict else {}
    version = pg_version(raw.get("pg_version")) or pg_version(raw.get("pg_version_num"))
    block = raw.get("block_size")
    if type(block) is not int or not 1024 <= block <= 65536:
        block = None
    lz4 = raw.get("lz4_status")
    if lz4 not in ("available", "unsupported", "unverified"):
        lz4 = "available" if raw.get("lz4") is True else "unverified"
    levels = raw.get("zstd_levels")
    levels = sorted({n for n in levels if type(n) is int and 1 <= n <= 22}) if type(levels) is list else []
    zstd_22 = 22 in levels if type(raw.get("zstd_levels")) is list else raw.get("zstd_22")
    if type(zstd_22) is not bool:
        available_max = raw.get("zstd_max_level")
        zstd_22 = available_max >= 22 if type(available_max) is int else None
    if not message:
        message = PHRASES[state]
        if state == "ready" and lz4 == "unsupported":
            message += " Эта сборка не поддерживает LZ4; режим будет отмечен как недоступный."
        elif state == "ready" and lz4 == "unverified":
            message += " Поддержку LZ4 не удалось подтвердить."
        elif state == "authentication" and console:
            message += " Если запрос пароля уже закрыт, нажмите «Проверить снова»."
        elif state == "authentication":
            message = "Вход в PostgreSQL не прошёл. Проверьте роль, базу и файл паролей либо запустите приложение из консоли для скрытого ввода."
        elif state == "not_ready" and version:
            if int(version.split(".")[0]) < 14:
                message = "Для эксперимента нужен PostgreSQL 14 или новее. Рекомендуется PostgreSQL 18."
            else:
                message = "PostgreSQL отвечает, но эксперимент недоступен. Проверьте права подключения и TEMP для выбранной базы."
        if state == "ready" and zstd_22 is False:
            message += " Библиотека ZSTD не подтверждает поддержку уровня 22."
    return {"state": state, "ready": state == "ready", "pg_version": version, "block_size": block,
            "lz4": lz4 == "available", "lz4_status": lz4, "zstd_22": zstd_22, "zstd_levels": levels,
            "message": message, "limits": LIMITS.copy()}


def _local_ip(value):
    try:
        return "%" not in value and ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def local_connection(env=None):
    """Use only the configured local TCP address or a local Unix socket."""
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    env = os.environ if env is None else env
    try:
        private = env.get("TOAST_LAB_DSN", "")
        options = conninfo_to_dict(private) if private else {}
        acceptable = {"host", "hostaddr", "port", "dbname", "user", "password", "passfile", "connect_timeout",
                      "application_name", "sslmode", "sslrootcert", "sslcert", "sslkey", "sslpassword"}
        if not options.keys() <= acceptable or env.get("PGSERVICE"):
            raise ValueError
        for param, var, default in (
            ("host", "PGHOST", HOST), ("port", "PGPORT", "5432"),
            ("dbname", "PGDATABASE", "postgres"), ("user", "PGUSER", "postgres"),
        ):
            options.setdefault(param, env.get(var) or default)
        host = options["host"]
        hostaddr = options.get("hostaddr") or env.get("PGHOSTADDR")
        if host.startswith("/") and "," not in host and os.name != "nt":
            if hostaddr:
                raise ValueError
        else:
            if not (host == "localhost" or _local_ip(host)) or (hostaddr and not _local_ip(hostaddr)):
                raise ValueError
            # Explicit hostaddr avoids external name resolution even for localhost.
            options["hostaddr"] = hostaddr or (HOST if host == "localhost" else host)
        port = options["port"]
        if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
            raise ValueError
        for param, var in (("password", "PGPASSWORD"), ("passfile", "PGPASSFILE")):
            if env.get(var):
                options.setdefault(param, env[var])
        options.update(connect_timeout=3, application_name="volkov-toast-lab", gssencmode="disable")
        secrets = tuple(filter(None, (private, options.get("password"), options.get("passfile"),
                                      options.get("sslpassword"), *(env.get(key) for key in PRIVATE_ENV))))
        return make_conninfo(**options), secrets
    except Exception:
        raise ValueError("Проверьте настройки PostgreSQL: адрес должен быть локальным, порт от 1 до 65535.") from None


def diagnose(dsn):
    """Classify a failed local probe without displaying the driver error."""
    from psycopg.conninfo import make_conninfo
    from psycopg.pq import ConnStatus, PGconn, Ping

    info = make_conninfo(dsn, connect_timeout=2).encode("utf-8")
    conn = PGconn.connect(info)
    try:
        if conn.status == ConnStatus.OK:
            return "not_ready"
        if conn.needs_password:
            return "authentication"
        # A libpq client normally has no SQLSTATE for handshake failures.
        # Used-password also covers rejection because of a wrong database name;
        # neither the public status nor the console says the password is wrong.
        if conn.used_password:
            return "authentication"
    finally:
        conn.finish()
    return "offline" if PGconn.ping(info) == Ping.NO_RESPONSE else "not_ready"


class Connection:
    """One bounded background probe; the console supplies secrets independently."""
    def __init__(self, backend, dsn, secrets, *, console=False, classifier=diagnose,
                 config_issue=None):
        self.backend, self.dsn = backend, dsn
        self.original_secrets = tuple(dict.fromkeys(secrets))
        self.secrets = self.original_secrets
        self.console, self.classifier, self.config_issue = console, classifier, config_issue
        self.cv, self.prompt = threading.Condition(), threading.Event()
        self.pending = self.active = self.closed = self.prompt_active = False
        self.generation = 0
        self.state = health_view("checking")
        self.worker = threading.Thread(target=self._serve, daemon=True, name="postgres-health")

    def start(self):
        self.worker.start()
        self.retry()

    def retry(self):
        with self.cv:
            if not (self.closed or self.pending or self.active):
                self.pending = True
                self.state = health_view("checking")
                self.cv.notify()
            return dict(self.state)

    def _serve(self):
        while True:
            with self.cv:
                self.cv.wait_for(lambda: self.pending or self.closed)
                if self.closed:
                    return
                self.active, self.pending = True, False
                dsn, generation = self.dsn, self.generation
            state = self._probe(dsn)
            with self.cv:
                self.active = False
                if self.closed:
                    return
                if generation != self.generation:
                    continue
                self.state = state
                if self.console and state["state"] == "authentication" and not self.prompt_active:
                    self.prompt.set()

    def _probe(self, dsn):
        if self.config_issue:
            return health_view("not_ready", message=self.config_issue)
        try:
            raw = self.backend.probe(dsn)
        except Exception:
            raw = {}
        if type(raw) is not dict:
            raw = {}
        if raw.get("ready") is True:
            return health_view("ready", raw=raw)
        version = pg_version(raw.get("pg_version")) or pg_version(raw.get("pg_version_num"))
        phase = raw.get("connection_state")
        if phase not in ("offline", "authentication", "not_ready"):
            try:
                phase = "not_ready" if version else self.classifier(dsn)
            except Exception:
                phase = "not_ready"
        return health_view(phase if phase in PHRASES else "not_ready", raw=raw, console=self.console)

    def snapshot(self):
        with self.cv:
            return dict(self.state)

    def credentials_if_ready(self):
        with self.cv:
            if self.state["ready"]:
                return self.dsn, self.secrets
            return None

    def begin_prompt(self):
        with self.cv:
            self.prompt.clear()
            if self.closed or self.prompt_active or self.state["state"] != "authentication":
                return False
            self.prompt_active = True
            return True

    def finish_prompt(self, password):
        from psycopg.conninfo import make_conninfo
        with self.cv:
            self.prompt_active = False
            if password and not self.closed:
                try:
                    self.dsn = make_conninfo(self.dsn, password=password)
                except Exception:
                    return
                self.secrets = tuple(dict.fromkeys((*self.original_secrets, password)))
                self.generation += 1
                self.state = health_view("checking")
                self.pending = True
                self.cv.notify()

    def stop(self):
        with self.cv:
            self.closed = True
            self.cv.notify()


def _csv_cell(value):
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) is str and value.lstrip("\ufeff \t\r\n\v\f").startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def export_csv(result):
    """One configuration per row; the unaggregated trials and plans are explicit JSON cells."""
    body = io.StringIO(newline="")
    writer = csv.writer(body, delimiter=";", lineterminator="\r\n")
    params = result.get("params", {})
    environment = result.get("environment", {})
    audit = {k: v for k, v in result.items() if k not in ("rows", "params", "environment", "raw")}
    prefix = ("params_rows", "params_value_bytes", "params_data_type", "params_repeat_pct",
              "params_seed", "params_repeats", "run_logical_bytes")
    scope = ("duration_unit", "time_statistic", "db_scope", "commit_scope", "encode_scope",
             "decode_scope", "restore_scope", "total_scope", "timing_scope")
    writer.writerow([*prefix, *ROW_FIELDS,
        *(f"{operation}_{key}" for operation in OP_NAMES for key in TIME_FIELDS),
        *scope, "environment_json", "verification_json", "plans_json", "raw_repeats_json",
        "operation_details_json", "result_metadata_json", "configuration_details_json"])
    raw = result.get("raw", {})
    for row in result["rows"]:
        operations = row.get("operations") or {}
        clean_raw = raw.get(row.get("id"), []) if type(raw) is dict else []
        if type(raw) is list:
            for field in ("id", "configuration_id", "mode", "variant"):
                selected = [item for item in raw if type(item) is dict and item.get(field) == row.get("id")]
                if selected:
                    clean_raw = selected
                    break
        stats = [
            (operations.get(op) or {}).get(name)
            for op in OP_NAMES for name in TIME_FIELDS
        ]
        fixed_scope = (
            "ms", "медиана зачётных повторов",
            "со стороны клиента: вызов SQL и получение данных либо подтверждения; без отдельного COMMIT",
            "со стороны клиента: отдельное ожидание подтверждения COMMIT, где применимо",
            "время сжатия ZSTD в Python, где применимо",
            "время декодирования ZSTD в Python, где применимо",
            "восстановление исходного типа из декодированных байтов в Python, где применимо",
            "полное время со стороны клиента; включает Python/COMMIT, где применимо; медианы не складывать",
            environment.get("timing_scope"),
        )
        others = {k: v for k, v in row.items()
                  if k not in (*ROW_FIELDS, "operations", "verification", "plans")}
        fields = [
            *(params.get(key) for key in DEFAULTS), result.get("logical_bytes"),
            *(row.get(field) for field in ROW_FIELDS), *stats,
            *fixed_scope, environment, row.get("verification"), row.get("plans"), clean_raw,
            operations, audit, others,
        ]
        writer.writerow([_csv_cell(value) for value in fields])
    return body.getvalue().encode("utf-8-sig")


class Job:
    def __init__(self, backend, history=None):
        self.backend = backend
        self.history = history
        self.lock = threading.Lock()
        self.id, self.data, self.csv = None, None, None

    def busy(self):
        with self.lock:
            return self.data is not None and self.data["state"] == "running"

    def start(self, params, dsn, secrets, name=""):
        with self.lock:
            if self.data and self.data["state"] == "running":
                return None
            self.id, self.csv = uuid4().hex, None
            self.data = {"state": "running", "done": 0, "total": 0, "mode": "",
                         "operation": "", "message": "Готовим исходные данные…"}
            token = self.id
            try:
                threading.Thread(target=self._work, args=(token, params, dsn, secrets, name), daemon=True,
                                 name="toast-current-run").start()
            except RuntimeError:
                self.id, self.data = None, None
                raise
            return token

    def _work(self, token, params, dsn, secrets, name):
        def progress(done, total, mode, operation, message):
            if (type(done) is int and type(total) is int and 0 <= done <= total
                    and all(type(s) is str for s in (mode, operation, message))):
                with self.lock:
                    self.data.update(done=done, total=total, mode=redact(mode, secrets)[:100],
                                     operation=redact(operation, secrets)[:100],
                                     message=redact(message, secrets)[:220])
        try:
            result = public_tree(self.backend.run_experiment(params, dsn, progress), secrets)
            if type(result) is not dict or type(result.get("rows")) is not list:
                raise ValueError
            if name:
                result["experiment_name"] = redact(name, secrets)
            json.dumps(result, allow_nan=False)
            exported = export_csv(result)
        except Exception:
            with self.lock:
                self.data.update(state="error", message="Измерения остановлены.", error=RUN_ERROR)
        else:
            saved = None
            warning = None
            if self.history is not None:
                try:
                    self.history.save(token, result)
                    saved = True
                except (OSError, ValueError, RuntimeError, TypeError):
                    saved, warning = False, SAVE_WARNING
            with self.lock:
                self.csv = exported
                self.data.update(state="done", done=self.data["total"],
                                 message="Эксперимент завершён.", result=result,
                                 history_saved=saved, history_warning=warning)

    def lookup(self, token):
        with self.lock:
            if token == self.id and self.data:
                return dict(self.data), self.csv
            return None, None


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, backend, port, assets, db, history=None):
        super().__init__((HOST, port), Handler)
        self.authority = f"{HOST}:{self.server_port}"
        self.origin = f"http://{self.authority}"
        self.assets = Path(assets).resolve()
        self.connection = db
        self.history = history
        self.job = Job(backend, history)

    def get_request(self):
        conn, peer = super().get_request()
        conn.settimeout(8)
        return conn, peer

    def handle_error(self, request, client_address):
        return  # Do not log request content, URLs, or exceptions containing connection details.


class Handler(BaseHTTPRequestHandler):
    server_version = "TOAST-Lab"
    sys_version = ""

    def log_message(self, fmt, *args):
        return

    def _reply(self, code, body, content_type, extra=None):
        self.close_connection = True
        self.send_response(code)
        for key, value in {
            "Content-Type": content_type, "Content-Length": str(len(body)), "Cache-Control": "no-store",
            "Content-Security-Policy": POLICY, "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer", "Cross-Origin-Resource-Policy": "same-origin",
            "X-Frame-Options": "DENY", "Connection": "close", **(extra or {}),
        }.items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass

    def _json(self, code, value):
        self._reply(code, json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"),
                    "application/json; charset=utf-8")

    def send_error(self, code, message=None, explain=None):
        self._json(code, {"error": "Некорректный запрос."})

    def _own(self, post=False):
        origin = self.headers.get_all("Origin")
        if (self.headers.get_all("Host") != [self.server.authority]
                or ((post or origin is not None) and origin != [self.server.origin])
                or self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site")):
            self._json(403, {"error": "Запрос доступен только на локальной странице лаборатории."})
            return False
        return True

    def do_GET(self):
        if not self._own():
            return
        if self.path in ("/api/health", "/api/health?retry=1"):
            db = self.server.connection
            self._json(200, db.retry() if self.path.endswith("?retry=1") else db.snapshot())
            return
        history = self.server.history
        if self.path == "/api/history":
            self._json(200, history.list() if history is not None else {"runs": [], "warning": None})
            return
        saved = HISTORY_ROUTE.fullmatch(self.path)
        if saved:
            record = history.get(saved[1]) if history is not None else None
            if record is None:
                self._json(404, {"error": "Сохранённый прогон не найден или недоступен."})
            elif saved[2]:
                try:
                    exported = export_csv(record["result"])
                except (ValueError, TypeError, AttributeError, KeyError, OverflowError, RecursionError):
                    self._json(422, {"error": "Не удалось подготовить CSV: сохранённая запись повреждена."})
                else:
                    self._reply(200, exported, "text/csv; charset=utf-8",
                                {"Content-Disposition": 'attachment; filename="toast-results.csv"'})
            else:
                self._json(200, record["result"])
            return
        match = RUN_ROUTE.fullmatch(self.path)
        if match:
            state, exported = self.server.job.lookup(match[1])
            if state is not None:
                if not match[2]:
                    self._json(200, state)
                elif state["state"] == "done" and exported is not None:
                    self._reply(200, exported, "text/csv; charset=utf-8",
                                {"Content-Disposition": 'attachment; filename="toast-results.csv"'})
                else:
                    self._json(409, {"error": "CSV доступен только для завершённого прогона."})
                return
        asset = ASSETS.get(self.path)
        if asset:
            filename, kind = asset
            path = self.server.assets / filename
            try:
                if path.is_file() and not path.is_symlink():
                    self._reply(200, path.read_bytes(), kind)
                    return
            except OSError:
                pass
        self._json(404, {"error": "Не найдено."})

    def do_POST(self):
        if not self._own(post=True):
            return
        if self.path != "/api/run":
            self._json(404, {"error": "Не найдено."})
            return
        headers = self.headers
        if len(headers.get_all("Content-Type", [])) != 1 or headers.get_content_type() != "application/json":
            self._json(415, {"error": "Параметры принимаются только в JSON."})
            return
        sizes = headers.get_all("Content-Length", [])
        if (len(sizes) != 1 or not re.fullmatch(r"[0-9]{1,10}", sizes[0])
                or headers.get_all("Transfer-Encoding") is not None):
            self._json(400, {"error": "Некорректный размер запроса."})
            return
        size = int(sizes[0])
        if size > 4096:
            self._json(413, {"error": "Запрос слишком большой."})
            return
        try:
            body = self.rfile.read(size)
        except (TimeoutError, ConnectionError):
            self._json(408, {"error": "Не удалось прочитать параметры."})
            return
        try:
            if len(body) != size:
                raise ValueError
            raw = json.loads(body.decode("utf-8"), object_pairs_hook=no_duplicate_keys,
                             parse_constant=reject_constant)
        except (ValueError, RecursionError):
            self._json(400, {"error": "Некорректный JSON или повтор параметра."})
            return
        try:
            name = raw.pop("experiment_name", "") if isinstance(raw, dict) else ""
            if not isinstance(name, str) or len(name) > 100 or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in name):
                raise ValueError("Название эксперимента должно занимать одну строку до 100 символов.")
            params = params_from_json(raw)
            name = name.strip() or f"{params['data_type']} · {params['rows']:,} строк".replace(",", " ")
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        if self.server.job.busy():
            self._json(409, {"error": "Уже выполняется один эксперимент."})
            return
        auth = self.server.connection.credentials_if_ready()
        if auth is None:
            self._json(503, {"error": "Подключите PostgreSQL или дождитесь проверки подключения."})
            return
        try:
            run = self.server.job.start(params, *auth, name=name)
        except RuntimeError:
            self._json(503, {"error": "Не удалось запустить эксперимент."})
            return
        if run is None:
            self._json(409, {"error": "Уже выполняется один эксперимент."})
        else:
            self._json(202, {"id": run})


def check_requirements():
    try:
        for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            name, version = line.split("==", 1)
            if importlib.metadata.version(name.split("[", 1)[0].strip()) != version.strip():
                return False
        import psycopg.pq
        import zstandard
        packed = zstandard.ZstdCompressor(level=22).compress(b"test")
        return psycopg.pq.__impl__ == "binary" and zstandard.ZstdDecompressor().decompress(packed) == b"test"
    except Exception:
        return False


def main():
    parser = argparse.ArgumentParser(description="Лаборатория сжатия PostgreSQL TOAST")
    parser.add_argument("--no-browser", action="store_true", help="Не открывать браузер")
    parser.add_argument("--no-prompt", action="store_true", help="Не запрашивать пароль консоли")
    parser.add_argument("--port", type=int, default=0, help="Локальный порт HTTP; 0 выбирает свободный")
    parser.add_argument("--check-deps", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.check_deps:
        return 0 if check_requirements() else 1
    if not 0 <= args.port <= 65535:
        parser.error("Нужен порт от 0 до 65535.")
    try:
        import engine
    except (ImportError, OSError):
        print("Не удалось загрузить зависимости. Запустите приложение через start.cmd или start.sh.", file=sys.stderr)
        return 2
    issue = None
    try:
        dsn, secrets = local_connection()
    except ValueError as exc:
        dsn, secrets, issue = "", (), str(exc)
    for key in PRIVATE_ENV:
        os.environ.pop(key, None)  # Do not pass an inherited secret to a browser child process.
    console = not args.no_prompt and sys.stdin.isatty() and sys.stderr.isatty()
    db = Connection(engine, dsn, secrets, console=console, config_issue=issue)
    try:
        history = HistoryStore(history_dir(), ROOT / "history_archive", sanitize=lambda result: public_tree(result, db.secrets))
        server = LocalServer(engine, args.port, ROOT / "static", db, history)
    except OSError:
        print("Не удалось открыть локальный порт. Попробуйте без --port.", file=sys.stderr)
        return 2
    with server:
        web = threading.Thread(target=server.serve_forever, daemon=True, name="toast-loopback")
        web.start()
        print(f"Лаборатория открыта: {server.origin}", flush=True)
        print("Чтобы выйти, нажмите Ctrl+C.", flush=True)
        if not args.no_browser:
            threading.Thread(target=webbrowser.open, args=(server.origin,), daemon=True).start()
        db.start()
        try:
            while web.is_alive():
                if db.prompt.wait(.2) and db.begin_prompt():
                    value = None
                    try:
                        with warnings.catch_warnings():
                            warnings.simplefilter("error", getpass.GetPassWarning)
                            value = getpass.getpass("Пароль локального PostgreSQL (ввод скрыт, Enter — пропустить): ")
                    except (EOFError, getpass.GetPassWarning):
                        print("Скрытый ввод недоступен. Пароль не принят.", file=sys.stderr)
                    finally:
                        db.finish_prompt(value)
                        value = None
        except KeyboardInterrupt:
            pass
        finally:
            db.stop()
            server.shutdown()
            web.join()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
