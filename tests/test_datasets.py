import hashlib
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import datasets


class DatasetsTest(unittest.TestCase):
    def config(self, **kw):
        return dict(rows=101, value_bytes=255, data_type="TEXT", repeat_pct=50, seed=76) | kw

    def test_exact_lengths_and_roundtrip_for_each_type(self):
        for typ, cls in (("TEXT", str), ("BYTEA", bytes), ("JSONB", dict)):
            with self.subTest(typ=typ):
                d = datasets.generate(self.config(data_type=typ))
                self.assertEqual(d.data_type, typ)
                self.assertEqual(d.logical_bytes, 101*255)
                self.assertEqual(len(d.values), 101)
                for i, (v, s) in enumerate(zip(d.values, d.serialized), 1):
                    self.assertIs(type(v), cls)
                    self.assertEqual(len(s), 255)
                    self.assertEqual(s, datasets.canonical(v, typ))
                    self.assertEqual(v, datasets.deserialize(s, typ))
                    if typ == "TEXT":
                        self.assertTrue(v.isascii())
                    if typ == "JSONB":
                        self.assertEqual(set(v), {"kind", "payload", "row"})
                        self.assertEqual(v["row"], i)
                        self.assertTrue(v["payload"].isascii())
                if typ == "BYTEA":
                    self.assertTrue(any(x > 127 for x in d.serialized[0]))

    def test_canonical_json_is_stable_and_utf8(self):
        left = {"row": 7, "kind": "тест", "payload": "пример"}
        right = {"payload": "пример", "kind": "тест", "row": 7}
        data = datasets.canonical(left, "JSONB")
        self.assertEqual(data, datasets.canonical(right, "JSONB"))
        self.assertIn("пример".encode(), data)
        self.assertEqual(left, datasets.deserialize(data, "JSONB"))

    def test_seed_repeatability_and_update_checks(self):
        for typ in datasets.DATA_TYPES:
            with self.subTest(typ=typ):
                cfg = self.config(data_type=typ, repeat_pct=100)
                a, b = [datasets.generate(cfg) for _ in range(2)]
                self.assertEqual(a, b)
                self.assertNotEqual(a.sha256, datasets.generate(cfg | {"seed": 77}).sha256)
                ids = [i for i, _ in a.updates]
                self.assertEqual(ids, sorted(set(ids)))
                self.assertEqual(len(ids), 10)
                modified = list(a.serialized)
                for (i, update), (j, serialized) in zip(a.updates, a.updates_serialized):
                    self.assertEqual(i, j)
                    self.assertIn(i, range(1, cfg["rows"]+1))
                    self.assertNotEqual(update, a.values[i-1])
                    self.assertNotEqual(serialized, modified[i-1])
                    self.assertEqual(len(serialized), cfg["value_bytes"])
                    self.assertEqual(serialized, datasets.canonical(update, typ))
                    modified[i-1] = serialized
                self.assertNotEqual(a.sha256, a.updated_sha256)
                self.assertEqual(a.updated_sha256, datasets.sha256_values(modified))

    def test_prescribed_content_prefix_and_shared_random_suffix(self):
        for typ in datasets.DATA_TYPES:
            none = datasets.generate(self.config(data_type=typ, repeat_pct=0))
            full = datasets.generate(self.config(data_type=typ, repeat_pct=100))
            for pct in (25, 50, 75):
                partial = datasets.generate(self.config(data_type=typ, repeat_pct=pct))
                for i in (0, 9, 100):
                    def raw(x):
                        v=x.values[i]
                        return v["payload"] if typ=="JSONB" else v
                    count=len(raw(partial))*pct//100
                    self.assertEqual(raw(partial)[:count],raw(full)[:count])
                    self.assertEqual(raw(partial)[count:],raw(none)[count:])

    def test_budget_is_checked_before_allocating(self):
        a = self.config(rows=100_000, value_bytes=1024)
        self.assertEqual(datasets.validate(a)[:2], (100_000, 1024))
        for kw in (dict(rows=100_000,value_bytes=2048),dict(value_bytes=64),
                   dict(rows=True),dict(seed=-1),dict(data_type="text"),dict(repeat_pct=101),
                   dict(repeats=11)):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                datasets.validate(self.config(**kw))

    def test_hash_shape_unambiguous(self):
        expected=hashlib.sha256(b"\0\0\0\x01a\0\0\0\x02bc").hexdigest()
        self.assertEqual(expected,datasets.sha256_values([b"a",b"bc"]))
        self.assertNotEqual(expected,datasets.sha256_values([b"ab",b"c"]))


if __name__ == "__main__":
    unittest.main()
