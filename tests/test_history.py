"""History durability, safety and offline HTTP regression tests."""
import csv
import http.client
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import history
import server


SECRET = 'local-test-secret-redaction'
DSN = f'postgresql://local-role:{SECRET}@localhost/database'
FIRST = '1' * 32
SECOND = '2' * 32
ARCHIVE = 'archive-sample'
WHEN = '2026-01-02T03:04:05Z'


def result(seed=12):
    p = server.DEFAULTS | {'rows': 100, 'seed': seed}
    return {'params': p, 'logical_bytes': p['rows'] * p['value_bytes'],
            'environment': {'pg_version': '18.4 (fixture)', 'block_size': 8192, 'password': SECRET,
                            'metadata': f'test {DSN}'},
            'rows': [{'id': 'external', 'status': 'ok', 'reason': None,
                      'operations': {'insert': {'db_ms': 1, 'commit_ms': 0.1, 'total_ms': 1.1}},
                      'verification': {'rows_verified': 100}, 'plans': {'index': {'nodes': []}}}],
            'raw': {'external': [{'trial': 1, 'operations': {'insert': {'total_ms': 1.1}}}]},
            'das': {'dsn': DSN, 'text': SECRET}}


class StoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root, self.archive = self.base/'user'/"history", self.base/'archive'
        self.archive.mkdir()
        self.store = history.HistoryStore(self.root, self.archive, sanitize=lambda value: server.public_tree(value,(SECRET,DSN)))

    def envelope(self, name, created_at=WHEN, payload=None):
        return {'id': name, 'created_at': created_at, 'result': result() if payload is None else payload}

    def test_round_trip_restart_sort_and_archive_is_read_only(self):
        self.assertEqual(self.store.list(),{'runs':[],'warning':None})
        archive = self.archive/f'{ARCHIVE}.json'
        archive.write_text(json.dumps(self.envelope(ARCHIVE,'2026-01-03T02:00:00+02:00')),encoding='utf-8')
        original = archive.read_bytes()
        self.store.save(FIRST,result(53),created_at=WHEN)
        self.store.save(SECOND,result(87),created_at='2026-01-04T03:04:05Z')
        restarted = history.HistoryStore(self.root,self.archive,sanitize=self.store.sanitize)
        groups = restarted.list()
        self.assertIsNone(groups['warning'])
        self.assertEqual([x['id'] for x in groups['runs']], [SECOND,ARCHIVE,FIRST])
        self.assertEqual([x['source'] for x in groups['runs']], ['local','archive','local'])
        self.assertEqual(groups['runs'][1]['created_at'],'2026-01-03T00:00:00.000000Z')
        self.assertEqual(restarted.get(FIRST)['result'],server.public_tree(result(53),(SECRET,DSN)))
        self.assertEqual(restarted.get(ARCHIVE)['result'],server.public_tree(result(),(SECRET,DSN)))
        self.assertNotIn(SECRET, (self.root/f'{FIRST}.json').read_text(encoding='utf-8'))
        self.assertEqual(archive.read_bytes(),original)
        with self.assertRaises((OSError,ValueError)):
            history.HistoryStore(self.archive/'new',self.archive,sanitize=self.store.sanitize).save(FIRST,result())
        self.assertFalse((self.archive/'new').exists())

    def test_corrupt_missing_mismatched_nonfinite_and_bad_paths(self):
        self.store.save(FIRST,result())
        (self.root/f'{SECOND}.json').write_bytes(b'{not json')
        (self.archive/'archive-wrong.json').write_text(json.dumps(self.envelope('wrong-id')),encoding='utf-8')
        floating=self.envelope('archive-float'); floating['result']['raw']['external'][0]['bad']='number-to-replace'
        (self.archive/'archive-float.json').write_text(json.dumps(floating).replace('"number-to-replace"','1e1000'),encoding='utf-8')
        try:
            (self.archive/'archive-link.json').symlink_to(self.root/f'{FIRST}.json')
        except (OSError, NotImplementedError):
            pass
        self.assertEqual(self.store.list()['warning'],history.READ_WARNING)
        self.assertEqual([x['id'] for x in self.store.list()['runs']],[FIRST])
        for ident in (SECOND,'archive-wrong','archive-float','archive-link','archive-missing','../archive-sample','../../password.txt','bad%2farchive','x'*90):
            self.assertIsNone(self.store.get(ident))
        self.assertEqual(self.store.get(FIRST)['result']['raw'],result()['raw'])

    def test_atomic_failure_and_duplicate_do_not_destroy_existing_record(self):
        self.store.save(FIRST,result(11))
        path = self.root/f'{FIRST}.json'
        original = path.read_bytes()
        with self.assertRaises(FileExistsError):
            self.store.save(FIRST,result(22))
        with patch.object(history.os,'replace',side_effect=OSError('private-filename')):
            with self.assertRaises(OSError):
                self.store.save(SECOND,result())
        self.assertEqual(path.read_bytes(),original)
        self.assertEqual(list(self.root.iterdir()),[path])
        unsuccessful=result(); unsuccessful['rows'][0]['status']='error'
        with self.assertRaises(ValueError):
            self.store.save(SECOND,unsuccessful)
        self.assertIsNone(self.store.get(SECOND))

    def test_metadata_cache_invalidates_without_caching_raw_results(self):
        self.store.save(FIRST,result(48))
        with patch.object(self.store,'_read',wraps=self.store._read) as read:
            self.assertEqual(self.store.list()['runs'][0]['params']['seed'],48)
            self.assertEqual(self.store.list()['runs'][0]['params']['seed'],48)
            self.assertEqual(read.call_count,1)
            self.store.get(FIRST)
            self.assertEqual(read.call_count,2)
            file=self.root/f'{FIRST}.json'
            replacement=self.envelope(FIRST,payload=result(562))
            file.write_text(json.dumps(replacement),encoding='utf-8')
            self.assertEqual(self.store.list()['runs'][0]['params']['seed'],562)
            self.assertEqual(read.call_count,3)
            self.assertNotIn('raw',next(iter(self.store._summaries.values()))[1])

    def test_root_defaults_local_override_and_invalid_root_warning(self):
        home = self.base/'home'
        self.assertEqual(history.history_dir({},platform='posix',home=home),home/'.local/share/volkov-toast-lab/history')
        self.assertEqual(history.history_dir({'XDG_DATA_HOME':str(self.base)},platform='posix',home=home),self.base/'volkov-toast-lab/history')
        self.assertEqual(history.history_dir({'LOCALAPPDATA':str(self.base)},platform='win32',home=home),self.base/'VolkovToastLab/history')
        self.assertEqual(history.history_dir({'TOAST_LAB_HISTORY_DIR':str(self.base)},platform='posix',home=home),self.base)
        self.root.parent.mkdir()
        self.root.write_text('occupied')
        self.assertEqual(self.store.list(),{'runs':[],'warning':history.READ_WARNING})


class Stub:
    def __init__(self,ready):
        self.ready=ready
        self.calls=0

    def probe(self, _):
        return {'ready': self.ready,'connection_state':'ready' if self.ready else 'offline'}

    def run_experiment(self, params, _, progress):
        self.calls+=1
        progress(1,1,'external','insert','Завершено')
        return result(params['seed'])


class OfflineHttpTest(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base=Path(temp.name)
        self.here=self.base/'history'
        self.assets=self.base/'static'; self.assets.mkdir(); (self.assets/'index.html').write_text('offline-ready')
        self.archive=self.base/'archive'; self.archive.mkdir()
        (self.archive/f'{ARCHIVE}.json').write_text(json.dumps({'id':ARCHIVE,'created_at':WHEN,'result':result(69)}),encoding='utf-8')

    def boot(self,ready):
        self.backend=Stub(ready)
        self.db=server.Connection(self.backend,DSN,(SECRET,DSN))
        store=history.HistoryStore(self.here,self.archive,sanitize=lambda value:server.public_tree(value,self.db.secrets))
        self.http=server.LocalServer(self.backend,0,self.assets,self.db,store)
        self.thread=threading.Thread(target=self.http.serve_forever,kwargs={'poll_interval':.02},daemon=True)
        self.thread.start(); self.db.start()
        self.addCleanup(self.close,self.http,self.thread,self.db)
        expected='ready' if ready else 'offline'
        self.poll('/api/health',lambda x:x['state']==expected)

    @staticmethod
    def close(http,thread,db):
        if thread.is_alive():
            db.stop(); http.shutdown(); thread.join(timeout=2); http.server_close()

    def request(self,path,params=None,headers=None):
        conn=http.client.HTTPConnection(server.HOST,self.http.server_port,timeout=2)
        try:
            if params is not None:
                conn.request('POST',path,json.dumps(params),{'Origin':self.http.origin,'Content-Type':'application/json'})
            else:
                conn.request('GET',path,headers=headers or {})
            response=conn.getresponse(); payload=response.read()
            self.assertNotIn(SECRET.encode(),payload)
            return response.status,payload
        finally:
            conn.close()

    def poll(self,path,where):
        for _ in range(120):
            status,payload=self.request(path)
            self.assertEqual(status,200)
            value=json.loads(payload)
            if where(value): return value
            time.sleep(.025)
        self.fail('HTTP job did not finish')

    def test_successful_current_run_survives_server_restart_and_pg_offline(self):
        self.boot(True)
        status,payload=self.request('/api/run',{'seed':70})
        self.assertEqual(status,202)
        ident=json.loads(payload)['id']
        run=self.poll(f'/api/run/{ident}',lambda x:x['state']=='done')
        self.assertIs(run['history_saved'],True)
        self.assertIsNone(run['history_warning'])
        self.assertEqual(len(json.loads(self.request('/api/history')[1])['runs']),2)
        csv_a=self.request(f'/api/run/{ident}/csv')[1]
        self.close(self.http,self.thread,self.db)
        self.boot(False)
        self.assertEqual(self.request('/')[0],200)
        self.assertEqual(self.request('/api/run',{})[0],503)
        self.assertEqual(self.backend.calls,0)
        self.assertEqual(self.request(f'/api/run/{ident}')[0],404)
        self.assertEqual(json.loads(self.request(f'/api/history/{ident}')[1]),run['result'])
        self.assertEqual(self.request(f'/api/history/{ident}/csv'),(200,csv_a))
        self.assertEqual(json.loads(self.request('/api/history')[1])['runs'][0]['id'],ident)
        csv_b=self.request(f'/api/history/{ARCHIVE}/csv')[1]
        self.assertEqual(list(csv.DictReader(io.StringIO(csv_b.decode('utf-8-sig')),delimiter=';'))[0]['params_seed'],'69')
        self.assertEqual(self.request('/api/history',headers={'Origin':'https://elsewhere.invalid'})[0],403)
        self.assertEqual(self.request('/api/history/..%2funknown')[0],404)

    def test_named_run_in_curated_history_after_restart(self):
        (self.archive / "course.ids").write_text(ARCHIVE, encoding="ascii")
        self.boot(True)
        self.assertEqual(self.request("/api/run", {"experiment_name": "a" * 101})[0], 400)
        title = "Текст · проба 1"
        status, body = self.request("/api/run", {"experiment_name": "  " + title + "  "})
        self.assertEqual(status, 202)
        ident = json.loads(body)["id"]
        run = self.poll(f"/api/run/{ident}", lambda item: item["state"] == "done")
        self.assertEqual(run["result"]["experiment_name"], title)
        self.close(self.http, self.thread, self.db)
        self.boot(False)
        items = json.loads(self.request("/api/history")[1])["runs"]
        self.assertEqual({item["id"] for item in items}, {ARCHIVE, ident})
        saved = next(item for item in items if item["id"] == ident)
        self.assertEqual(saved["experiment_name"], title)
        self.assertEqual(json.loads(self.request(f"/api/history/{ident}")[1])["experiment_name"], title)

    def test_corrupted_csv_shape_returns_structured_error_offline(self):
        bad = result(); bad['rows'][0]['operations']={'insert':['bad shape']}
        (self.archive/'archive-bad.json').write_text(json.dumps({'id':'archive-bad','created_at':WHEN,'result':bad}),encoding='utf-8')
        self.boot(False)
        status,body=self.request('/api/history/archive-bad/csv')
        self.assertEqual(status,422)
        self.assertIn('запись повреждена',json.loads(body)['error'])
        self.assertEqual(self.request('/api/history')[0],200)

    def test_job_stays_done_if_storage_is_unavailable(self):
        self.here.write_text('not a directory')
        self.boot(True)
        status,payload=self.request('/api/run',{'seed':18}); self.assertEqual(status,202)
        ident=json.loads(payload)['id']
        run=self.poll(f'/api/run/{ident}',lambda x:x['state']=='done')
        self.assertIs(run['history_saved'],False)
        self.assertEqual(run['history_warning'],history.SAVE_WARNING)
        self.assertEqual(run['result']['params']['seed'],18)
        self.assertEqual(self.request(f'/api/run/{ident}/csv')[0],200)
        self.assertEqual(self.request(f'/api/history/{ident}')[0],404)
        self.assertEqual(json.loads(self.request('/api/history')[1])['warning'],history.READ_WARNING)


if __name__ == '__main__':
    unittest.main()
