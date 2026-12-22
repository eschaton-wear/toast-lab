"""Deterministic engine checks and optional disposable PostgreSQL integration tests."""
import json
from math import isclose
import os
from statistics import median
import unittest
from unittest.mock import patch

import psycopg
import zstandard as zstd

import datasets
import engine


class EngineUnitTest(unittest.TestCase):
    def test_exact_matrix_and_defaults(self):
        self.assertEqual([m.id for m in engine.MODES], ['external','pglz','lz4'] + [f'zstd-{i}' for i in range(1,23)])
        self.assertTrue(all(m.strategy == 'EXTERNAL' for m in engine.MODES[3:]))
        self.assertEqual(engine._normalize({})['repeats'], 10)
        self.assertEqual(engine._normalize({'rows':100_000,'value_bytes':1024})['rows'],100_000)
        for p in ({'rows':99},{'rows':100_001},{'value_bytes':127},{'rows':100_000,'value_bytes':2048},
                  {'data_type':'text'},{'repeats':11},{'repeat_pct':101},{'dsn':'never-echo'}):
            with self.subTest(p=p), self.assertRaises(ValueError) as error:
                engine._normalize(p)
            self.assertNotIn('never-echo',str(error.exception))

    def test_all_real_zstd_levels_and_strict_frame_validation(self):
        self.assertEqual(engine._levels(),list(range(1,23)))
        raw=b'recoverable payload\0' * 40
        frame=zstd.ZstdCompressor(level=22,write_checksum=True).compress(raw)
        codec=zstd.ZstdDecompressor()
        self.assertEqual(engine._decode(codec,frame,len(raw)),raw)
        for candidate, n in [(frame,len(raw)+1),(frame[:-1],len(raw)),(frame+b'extra',len(raw)),(b'invalid',len(raw))]:
            with self.subTest(n=n), self.assertRaises(engine.ExperimentError):
                engine._decode(codec,candidate,n)

    def test_typed_and_byte_checks_reject_wrong_payload_even_with_correct_keys(self):
        v0, v1 = {'row':1,'payload':'a'}, {'row':2,'payload':'b'}
        c0,c1=(datasets.canonical(v,'JSONB') for v in (v0,v1))
        self.assertEqual(engine._verify([(2,v1),(1,v0)],(1,2),(c0,c1),(v0,v1),'JSONB'),[c0,c1])
        for fetched in [[(1,v1),(2,v0)],[(1,v0),(1,v0)],[(1,c0),(2,c1)],[(1,v0)]]:
            with self.subTest(fetched=fetched), self.assertRaises(engine.ExperimentError):
                engine._verify(fetched,(1,2),(c0,c1),(v0,v1),'JSONB')

    def test_canonical_ratio_is_separate_from_frames_and_physical_total(self):
        base=engine._empty_row(engine.MODES[3],4096)
        sizes={'stored_bytes':4300,'total_bytes':8192,'heap_bytes':8192,'toast_bytes':0,
               'index_bytes':0,'frame_bytes':4200,'update_frame_bytes':420}
        def observation(x,y,z):
            t=dict.fromkeys(engine._TIMES)
            return sizes | {'verification':{},'operations':{op:t|{'db_ms':x,'encode_ms':y,'total_ms':z} for op in engine.OPERATIONS}}
        row=engine._reduce(base,[observation(1,100,101),observation(100,1,101),observation(10,10,20)],{})
        self.assertEqual(row['ratio'],4096/4300)
        self.assertLess(row['saving_pct'],0)
        self.assertEqual(row['frame_ratio'],4096/4200)
        self.assertEqual(row['operations']['insert']['total_ms'],101)
        self.assertEqual(row['operations']['insert']['db_ms'],10)
        self.assertEqual(row['operations']['insert']['encode_ms'],10)

    def test_credential_safe_connection_failure(self):
        secret='not-shown-in-output'
        dsn='postgresql://test:'+secret+'@127.0.0.1/bench'
        with patch.object(engine.psycopg,'connect',side_effect=psycopg.OperationalError(secret)):
            status=engine.probe(dsn)
            self.assertFalse(status['ready'] or status['lz4'])
            self.assertEqual(status['lz4_status'],'unverified')
            self.assertNotIn(secret,json.dumps(status))
            with self.assertRaises(engine.ExperimentError) as caught:
                engine.run_experiment({},dsn)
            self.assertNotIn(secret,str(caught.exception))
            self.assertTrue(caught.exception.__suppress_context__)


@unittest.skipUnless(os.environ.get('TOAST_LAB_DSN'),'new disposable PostgreSQL fixture not supplied')
class EngineLivePostgresTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn=os.environ['TOAST_LAB_DSN']
        cls.environment=engine.probe(cls.dsn)
        if not cls.environment['ready']:
            raise AssertionError(cls.environment['message'])

    def test_all_operations_all_levels_all_types_with_unchanged_other_session(self):
        with psycopg.connect(self.dsn,autocommit=True) as sentinel:
            sentinel.execute('CREATE TEMP TABLE volkov_toast_trial(marker text)')
            sentinel.execute("INSERT INTO pg_temp.volkov_toast_trial VALUES ('isolated')")
            for logical_type in ('BYTEA','TEXT','JSONB'):
                with self.subTest(logical_type=logical_type):
                    params={'rows':100,'value_bytes':2048,'data_type':logical_type,'repeat_pct':80,'seed':20261217,'repeats':2}
                    progress=[]
                    outcome=engine.run_experiment(params,self.dsn,lambda *s:progress.append(s))
                    self.assertEqual(outcome['params'],params)
                    self.assertEqual(outcome['logical_bytes'],204800)
                    self.assertEqual(len(outcome['rows']),25)
                    self.assertEqual(outcome['environment']['zstd_levels'],list(range(1,23)))
                    self.assertEqual(progress[0][:2],(0,275))
                    self.assertEqual(progress[-1][:2],(275,275))
                    self.assertEqual([item[0] for item in progress],sorted(item[0] for item in progress))
                    d=datasets.generate(params)
                    baseline=outcome['rows'][0]['total_bytes']
                    for row in outcome['rows']:
                        if row['id']=='lz4' and not self.environment['lz4']:
                            self.assertEqual(row['status'],'unavailable')
                            self.assertIsNone(row['total_bytes'])
                            continue
                        self.assertEqual(row['status'],'ok',(row['id'],row['reason']))
                        self.assertEqual(row['heap_bytes']+row['index_bytes']+row['toast_bytes'],row['total_bytes'])
                        self.assertEqual(row['ratio'],d.logical_bytes/row['stored_bytes'])
                        self.assertTrue(isclose(row['physical_saving_pct'],100*(1-row['total_bytes']/baseline),abs_tol=1e-10))
                        ver=row['verification']
                        self.assertEqual(ver['sha256_input'],d.sha256)
                        self.assertEqual(ver['sha256_readback'],d.sha256)
                        self.assertEqual(ver['sha256_readback_updated'],d.updated_sha256)
                        self.assertEqual(ver['sha256_updated_subset'],d.update_sha256)
                        self.assertTrue(ver['typed_values_equal'] and ver['canonical_bytes_equal'])
                        self.assertEqual(ver['rows_verified'],100)
                        self.assertEqual(ver['updated_rows'],10)
                        self.assertEqual(sum(ver['actual_methods'].values()),100)
                        trials=outcome['raw'][row['id']]
                        self.assertEqual(len(trials),2)
                        self.assertEqual(list(row['operations']),list(engine.OPERATIONS))
                        for op in engine.OPERATIONS:
                            timing=row['operations'][op]
                            self.assertGreater(timing['db_ms'],0)
                            self.assertGreaterEqual(timing['total_ms'],timing['db_ms'])
                            for key,value in timing.items():
                                raw=[a['operations'][op][key] for a in trials]
                                self.assertEqual(value,median(raw) if raw[0] is not None else None)
                            self.assertEqual(timing['commit_ms'] is not None,op in ('insert','update'))
                            plan=row['plans'][op]
                            self.assertGreaterEqual(plan['server_ms'],0)
                            self.assertTrue(plan['nodes'])
                            if op in ('index','range'):
                                self.assertIn('Index Scan',[node['Node Type'] for node in plan['nodes']])
                            if op=='scan':
                                self.assertIn('Seq Scan',[node['Node Type'] for node in plan['nodes']])
                        if row['codec']=='ZSTD':
                            self.assertEqual(ver['stored_type'],'bytea')
                            self.assertEqual(ver['actual_methods'],{'none':100})
                            independently=zstd.ZstdCompressor(level=row['level'],write_checksum=True)
                            self.assertEqual(row['frame_bytes'],sum(len(independently.compress(x)) for x in d.serialized))
                            self.assertGreater(row['operations']['insert']['encode_ms'],0)
                            self.assertGreater(row['operations']['scan']['decode_ms'],0)
                            self.assertIsNone(row['codec_time_reason'])
                        else:
                            self.assertEqual(ver['stored_type'],logical_type.lower())
                            self.assertIsNone(row['frame_bytes'])
                            self.assertIsNone(row['operations']['insert']['encode_ms'])
                            self.assertIsNone(row['operations']['scan']['decode_ms'])
                            self.assertTrue(row['codec_time_reason'])
                    self.assertEqual(sentinel.execute('SELECT marker FROM pg_temp.volkov_toast_trial').fetchone(),('isolated',))


if __name__ == '__main__':
    unittest.main()
