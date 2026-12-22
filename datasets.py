"""Reproducible typed data for the TOAST experiments; no database or filesystem access.

value_bytes means the byte length of the canonical logical representation, not
PostgreSQL storage or protocol size. JSON's compact UTF-8 envelope is included.
The repeat_pct applies only to the generated content (not the JSON envelope).
"""
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import hashlib
import json
import random

DATA_TYPES = ("TEXT", "JSONB", "BYTEA")
MIN_ROWS, MAX_ROWS = 100, 100_000
MIN_VALUE_BYTES, MAX_VALUE_BYTES = 128, 65_536
MAX_LOGICAL_BYTES = 128 * 1024**2
ASCII_ALPHABET = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
_ASCII_TABLE = bytes(ASCII_ALPHABET[i & 63] for i in range(256))
_JSON_EMPTY_FIXED = len(b'{"kind":"sample","payload":"","row":}')  # Does not include the row number.


@dataclass(frozen=True, slots=True)
class Dataset:
    """IDs are 1-based positions in values; update IDs are sorted and unique."""

    data_type: str
    values: tuple
    serialized: tuple[bytes, ...]
    updates: tuple[tuple[int, object], ...]
    updates_serialized: tuple[tuple[int, bytes], ...]
    logical_bytes: int
    sha256: str
    updated_sha256: str
    update_sha256: str


def _integer(params, name, minimum, maximum):
    try:
        n = params[name]
    except KeyError:
        raise ValueError(f"Не задан параметр {name}.") from None
    if type(n) is not int or not minimum <= n <= maximum:
        raise ValueError(f"{name}: требуется целое число от {minimum} до {maximum}.")
    return n


def validate(params: Mapping) -> tuple[int, int, str, int, int]:
    """Validate before allocating the dataset; the limit is logical bytes only."""
    if not isinstance(params, Mapping):
        raise ValueError("Ожидаются параметры набора данных.")
    rows = _integer(params, "rows", MIN_ROWS, MAX_ROWS)
    size = _integer(params, "value_bytes", MIN_VALUE_BYTES, MAX_VALUE_BYTES)
    pct = _integer(params, "repeat_pct", 0, 100)
    seed = _integer(params, "seed", 0, 2**32 - 1)
    typ = params.get("data_type")
    if type(typ) is not str or typ not in DATA_TYPES:
        raise ValueError("Тип данных: TEXT, JSONB или BYTEA.")
    if "repeats" in params:
        _integer(params, "repeats", 1, 10)
    if rows * size > MAX_LOGICAL_BYTES:
        raise ValueError("Общий логический объём превышает 128 МиБ. Сократите число или размер значений.")
    return rows, size, typ, pct, seed


def canonical(value, data_type: str) -> bytes:
    """Canonical representation used for checksums and as the Zstandard input."""
    if data_type == "BYTEA":
        if not isinstance(value, (bytes, bytearray, memoryview)):
            raise TypeError("BYTEA expects bytes.")
        return bytes(value)
    if data_type == "TEXT":
        if not isinstance(value, str):
            raise TypeError("TEXT expects str.")
        return value.encode("utf-8")
    if data_type == "JSONB":
        if not isinstance(value, dict):
            raise TypeError("This JSONB laboratory uses object values.")
        return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    raise ValueError("Unknown data_type.")


def deserialize(buf, data_type: str):
    """Recover the logical type after decompressing a canonical value."""
    if not isinstance(buf, (bytes, bytearray, memoryview)):
        raise TypeError("A byte buffer is required.")
    data = bytes(buf)
    if data_type == "BYTEA":
        return data
    if data_type == "TEXT":
        return data.decode("utf-8")
    if data_type == "JSONB":
        value = json.loads(data.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("A JSONB object is required.")
        return value
    raise ValueError("Unknown data_type.")


def sha256_values(serialized: Iterable[bytes]) -> str:
    """Hash 4-byte unsigned big-endian lengths followed by each row's canonical bytes."""
    digest = hashlib.sha256()
    for payload in serialized:
        digest.update(len(payload).to_bytes(4, "big"))
        digest.update(payload)
    return digest.hexdigest()


def _updates_hash(entries: Iterable[tuple[int, bytes]]) -> str:
    digest = hashlib.sha256()
    for key, payload in entries:
        digest.update(key.to_bytes(4, "big"))
        digest.update(len(payload).to_bytes(4, "big"))
        digest.update(payload)
    return digest.hexdigest()


def _typed(raw: bytes, typ: str, i: int):
    if typ == "BYTEA":
        return raw
    text = raw.decode("ascii")
    if typ == "TEXT":
        return text
    return {"kind": "sample", "payload": text, "row": i}


def _different_first(raw: bytes, typ: str) -> bytes:
    if typ == "BYTEA":
        return bytes((raw[0] ^ 1,)) + raw[1:]
    return (b"B" if raw[0] == 65 else b"A") + raw[1:]


def _content(rng, template: bytes, length: int, pct: int, text_alphabet: bool) -> bytes:
    prefix_len = length * pct // 100
    prefix = (template * ((prefix_len + 31) // 32))[:prefix_len]
    if prefix_len == length:
        return prefix
    # Draw a fixed-length random row, then replace its prefix. Across percentages,
    # the random suffix for the same row agrees wherever both suffixes overlap.
    suffix = rng.randbytes(length)[prefix_len:]
    return prefix + (suffix.translate(_ASCII_TABLE) if text_alphabet else suffix)


def generate(params: Mapping) -> Dataset:
    """Construct one source dataset and a genuinely changed UPDATE fixture.

    A deterministic 10% of IDs are selected without replacement; update and
    original content use independent, fixed-seed streams. An accidental equal
    replacement is deterministically changed without altering its size.
    """
    rows, size, typ, pct, seed = validate(params)
    text_alphabet = typ != "BYTEA"
    original_rng = random.Random(seed ^ 0x5E70011D)
    alter_rng = random.Random(seed ^ 0xD4EE5C90)
    id_rng = random.Random(seed ^ 0x70D52AA3)
    update_ids = set(id_rng.sample(range(1, rows + 1), max(1, rows // 10)))
    shared = original_rng.randbytes(32)
    alternate = alter_rng.randbytes(32)
    if text_alphabet:
        shared = shared.translate(_ASCII_TABLE)
        alternate = alternate.translate(_ASCII_TABLE)
    if alternate == shared:
        alternate = _different_first(alternate, typ)
    values, serialized, updates, updates_serialized = [], [], [], []
    for i in range(1, rows + 1):
        content_size = size - (_JSON_EMPTY_FIXED + len(str(i))) if typ == "JSONB" else size
        raw = _content(original_rng, shared, content_size, pct, text_alphabet)
        original = _typed(raw, typ, i)
        wire = canonical(original, typ)
        if len(wire) != size:
            raise RuntimeError("The generated canonical value has an incorrect size.")
        values.append(original)
        serialized.append(wire)
        if i not in update_ids:
            continue
        new_raw = _content(alter_rng, alternate, content_size, pct, text_alphabet)
        if raw == new_raw:
            new_raw = _different_first(new_raw, typ)
        new_value = _typed(new_raw, typ, i)
        new_wire = canonical(new_value, typ)
        if new_wire == wire or len(new_wire) != size:
            raise RuntimeError("UPDATE must change the value and preserve its canonical size.")
        updates.append((i, new_value))
        updates_serialized.append((i, new_wire))

    update_map = dict(updates_serialized)
    return Dataset(
        data_type=typ, values=tuple(values), serialized=tuple(serialized),
        updates=tuple(updates), updates_serialized=tuple(updates_serialized),
        logical_bytes=sum(map(len, serialized)), sha256=sha256_values(serialized),
        updated_sha256=sha256_values(update_map.get(i, s) for i, s in enumerate(serialized, 1)),
        update_sha256=_updates_hash(updates_serialized),
    )
