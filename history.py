"""Private local JSON history and a separately packaged read-only archive."""
from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from threading import Lock

LOCAL_ID = re.compile(r"[0-9a-f]{32}\Z")
ARCHIVE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,79}\Z")
MAX_ENTRY_BYTES = 32 * 1024**2
SUMMARY_CACHE_SIZE = 128
SAVE_WARNING = "Эксперимент завершён, но его не удалось записать в локальную историю. Скачайте CSV до закрытия приложения."
READ_WARNING = "Часть истории недоступна: повреждённые или недоступные записи пропущены."


def history_dir(environ=None, *, platform=None, home=None):
    env = os.environ if environ is None else environ
    platform = sys.platform if platform is None else platform
    home = Path.home() if home is None else Path(home)
    if env.get("TOAST_LAB_HISTORY_DIR"):
        return Path(env["TOAST_LAB_HISTORY_DIR"]).expanduser().absolute()
    if platform == "win32":
        base = Path(env["LOCALAPPDATA"]) if env.get("LOCALAPPDATA") else home / "AppData" / "Local"
        return base / "VolkovToastLab" / "history"
    if platform == "darwin":
        return home / "Library" / "Application Support" / "VolkovToastLab" / "history"
    base = Path(env["XDG_DATA_HOME"]) if env.get("XDG_DATA_HOME") else home / ".local" / "share"
    if not base.is_absolute():
        base = home / ".local" / "share"
    return base / "volkov-toast-lab" / "history"


def _timestamp(value):
    if type(value) is not str or len(value) > 40:
        raise ValueError("Invalid run time")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Run time requires an offset")
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _check_result(value):
    if (type(value) is not dict or type(value.get("params")) is not dict
            or type(value.get("environment")) is not dict or type(value.get("rows")) is not list
            or type(value.get("raw")) not in (dict, list) or type(value.get("logical_bytes")) is not int
            or value["logical_bytes"] <= 0 or not value["rows"]
            or any(type(row) is not dict for row in value["rows"])
            or not any(row.get("status") == "ok" for row in value["rows"])):
        raise ValueError("Invalid or unsuccessful result")
    return value


def _distinct_keys(pairs):
    value = {}
    for key, entry in pairs:
        if key in value:
            raise ValueError("Duplicate JSON key")
        value[key] = entry
    return value


def _no_nonfinite(_):
    raise ValueError("Non-finite JSON number")


class HistoryStore:
    def __init__(self, directory, archive=None, *, sanitize):
        self.directory = Path(directory)
        self.archive = Path(archive) if archive is not None else None
        self.sanitize = sanitize
        self._summaries = OrderedDict()
        self._summary_lock = Lock()

    def _local_root(self):
        if self.directory.is_symlink():
            raise OSError("History root cannot be a symbolic link")
        root = self.directory.resolve()
        if self.archive is not None and root.is_relative_to(self.archive.resolve()):
            raise OSError("Local history cannot write into the archive")
        return root

    @staticmethod
    def _read(path):
        if path.is_symlink():
            raise OSError("History entries may not be symbolic links")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_ENTRY_BYTES:
                raise OSError("History entry is not a bounded regular file")
            blob = stream.read(MAX_ENTRY_BYTES + 1)
        if len(blob) > MAX_ENTRY_BYTES:
            raise OSError("History entry exceeds the reading limit")
        return json.loads(blob, object_pairs_hook=_distinct_keys, parse_constant=_no_nonfinite)

    def save(self, ident, result, *, created_at=None):
        if type(ident) is not str or LOCAL_ID.fullmatch(ident) is None:
            raise ValueError("Invalid local run ID")
        result = _check_result(self.sanitize(result))
        created_at = _timestamp(created_at if created_at is not None else datetime.now(timezone.utc).isoformat())
        envelope = {"id": ident, "created_at": created_at, "result": result}
        encoded = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(encoded) > MAX_ENTRY_BYTES:
            raise ValueError("History result exceeds the writing limit")
        root = self._local_root()
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        dest = root / f"{ident}.json"
        if dest.exists() or dest.is_symlink():
            raise FileExistsError("Existing history timestamp will not be overwritten")
        fd, scratch = tempfile.mkstemp(prefix=".run-", suffix=".tmp", dir=root)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(scratch, dest)
        finally:
            try:
                os.unlink(scratch)
            except FileNotFoundError:
                pass
        if hasattr(os, "O_DIRECTORY"):
            # Some filesystem/platform combinations do not support sync on a directory.
            # Existing file data has already been synced and rename remains atomic there.
            try:
                fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            except OSError:
                pass
        return created_at

    def _entry(self, path, ident, source):
        data = self._read(path)
        if type(data) is not dict or data.get("id") != ident:
            raise ValueError("Invalid history record ID")
        timestamp = _timestamp(data.get("created_at"))
        result = _check_result(self.sanitize(data.get("result")))
        # Protect subsequent normal JSON/CSV encoding even against exponent overflow (1e1000).
        json.dumps(result, ensure_ascii=False, allow_nan=False)
        return {"id": ident, "source": source, "created_at": timestamp, "result": result}

    def _providers(self):
        yield "local", self._local_root, LOCAL_ID
        if self.archive is not None:
            def archive_root():
                if self.archive.is_symlink():
                    raise OSError("Archive root cannot be a symbolic link")
                return self.archive
            yield "archive", archive_root, ARCHIVE_ID

    @staticmethod
    def _identity(path):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_ENTRY_BYTES:
            raise OSError("History entry is not a bounded regular file")
        return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size

    def _summary(self, path, ident, source):
        key = source, path
        stamp = self._identity(path)
        with self._summary_lock:
            cached = self._summaries.get(key)
            if cached and cached[0] == stamp:
                self._summaries.move_to_end(key)
                return self.sanitize(cached[1])
        record = self._entry(path, ident, source)
        result = record["result"]
        summary = {"id": ident, "source": source, "created_at": record["created_at"],
                   "params": result["params"], "environment": result["environment"]}
        name = result.get("experiment_name")
        if isinstance(name, str) and name.strip():
            summary["experiment_name"] = name.strip()
        # Never cache complete measurements; reread changed files and details from disk.
        if self._identity(path) == stamp:
            with self._summary_lock:
                self._summaries[key] = stamp, summary
                self._summaries.move_to_end(key)
                while len(self._summaries) > SUMMARY_CACHE_SIZE:
                    self._summaries.popitem(last=False)
        return self.sanitize(summary)

    def list(self):
        entries = {}
        # Include the curated set plus named experiments created on this machine.
        curated = self.archive is not None and (self.archive / "course.ids").is_file()
        if curated:
            try:
                allowed_ids = set((self.archive / "course.ids").read_text(encoding="ascii").splitlines())
            except (OSError, UnicodeError):
                return {"runs": [], "warning": READ_WARNING}
        errors = False
        for source, provider, allowed in self._providers():
            try:
                root = provider()
                for path in root.iterdir():
                    ident = path.stem
                    if curated and source == "archive" and ident not in allowed_ids:
                        continue
                    if path.suffix != ".json" or allowed.fullmatch(ident) is None or ident in entries:
                        continue
                    try:
                        summary = self._summary(path, ident, source)
                        if curated and ident not in allowed_ids and not summary.get("experiment_name"):
                            continue
                        entries[ident] = summary
                    except (OSError, ValueError, UnicodeError, RecursionError, OverflowError, TypeError):
                        errors = True
            except FileNotFoundError:
                continue  # First launch or a distribution with no packaged examples.
            except (OSError, ValueError, RuntimeError):
                errors = True
        return {"runs": sorted(entries.values(), key=lambda row: (row["created_at"], row["id"]), reverse=True),
                "warning": READ_WARNING if errors else None}

    def get(self, ident):
        if type(ident) is not str or ARCHIVE_ID.fullmatch(ident) is None:
            return None
        for source, provider, allowed in self._providers():
            if allowed.fullmatch(ident) is None:
                continue
            try:
                return self._entry(provider() / f"{ident}.json", ident, source)
            except (OSError, ValueError, UnicodeError, RuntimeError, OverflowError, TypeError):
                continue
        return None
