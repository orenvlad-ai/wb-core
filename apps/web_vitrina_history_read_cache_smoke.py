"""HTTP cache parity, live file invalidation and bounded retention on local fixtures."""
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import os
import sqlite3
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.web_vitrina_history_rolling14_smoke import fixture, unit
from apps.web_vitrina_history_store_smoke import expect_error
from packages.application.web_vitrina_history_compiler import digest
from packages.application.web_vitrina_history_store import HistoryStore, HistoryUnavailable, _json
from packages.application.web_vitrina_history_http_read import read_history_page
from packages.application.web_vitrina_history_read_cache import HistoryReadCache, HttpHistoryReadCache


def check_mixed_catalog_window(root):
    """Simulate the decoded sizes of two catalogs without allocating 132 MiB."""
    cache = HttpHistoryReadCache()
    files = [root / 'catalogs' / f'test-{n}.json' for n in range(3)]
    for n, path in enumerate(files):
        path.write_text(str(n))
    calls = []

    def read(path):
        def decode():
            calls.append(path)
            return int(path.read_text())
        return cache.load(path, decode)

    # The cache includes a 25% allowance on top of the deep size.
    with patch('packages.application.web_vitrina_history_read_cache._retained_size',
               return_value=53 * 1024 * 1024):
        for _ in range(3):
            assert [read(files[i]) for i in (0, 1, 0)] == [0, 1, 0]
        assert calls == files[:2]
        assert read(files[2]) == 2
        assert read(files[0]) == 0
        assert read(files[1]) == 1
        assert calls == [*files, files[1]]
        assert len(cache.catalogs._entries) == 2
        assert cache.catalogs.retained_bytes <= cache.catalogs.max_bytes <= 192 * 1024 * 1024
        assert not cache.days._entries
    for path in files:
        path.unlink()


def publish(store, catalog, days, change=None):
    units = {day: unit(catalog, day) for day in days}
    if change:
        change(units)
    vector = {"coverage": "complete_frozen_native_v1", "epoch": "fixture",
              "dates": {day: digest(value) for day, value in units.items()}}
    return store.update(vector=vector, catalog=catalog, compile_day=units.__getitem__, revalidate=lambda: vector)


def main():
    with TemporaryDirectory(prefix="history-http-cache-") as directory:
        root=Path(directory)
        writer=HistoryStore(root)
        catalog=fixture()
        days=["2026-04-18", "2026-04-19", "2026-04-20"]
        original=publish(writer,catalog,days)["edition_id"]
        check_mixed_catalog_window(root)
        cache=HistoryReadCache()
        cached=HistoryStore(root,read_cache=cache)
        args=dict(date_from=days[0],date_to=days[-1],edition_id=original)
        before={str(p.relative_to(root)):(p.stat().st_size,p.stat().st_mtime_ns) for p in root.rglob('*') if p.is_file()}
        for scope in ("catalog","total","summary","sku"):
            assert read_history_page(cached,scope=scope,**args)==read_history_page(writer,scope=scope,**args)
        # Warm requests must not decode/rehash the catalog or read day metadata.
        with patch('packages.application.web_vitrina_history_store._read', wraps=__import__(
                'packages.application.web_vitrina_history_store',fromlist=['_read'])._read) as reads:
            read_history_page(cached,scope="catalog",**args)
            assert not any('/catalogs/' in str(call.args[0]) for call in reads.call_args_list)
        with patch.object(cached,'_open_day',side_effect=AssertionError('warm metadata opened a day')):
            read_history_page(cached,scope="catalog",**args)
        # Mutating returned rows/provenance cannot damage cached catalog objects.
        result=cached.read(scope="sku",**args)
        result['rows'][0]['values']['metric_label'][0]='MUTATED'
        assert cached.read(scope="sku",**args)==writer.read(scope="sku",**args)
        assert before=={str(p.relative_to(root)):(p.stat().st_size,p.stat().st_mtime_ns) for p in root.rglob('*') if p.is_file()}
        # New CURRENT is seen immediately; explicitly pinned old edition stays old.
        def change(units): units[days[-1]]['cells']['TOTAL|stock'][0:2]=[999,'999']
        fresh=publish(writer,catalog,days,change)["edition_id"]
        assert fresh!=original
        assert cached.read(date_from=days[0],date_to=days[-1])['edition_id']==fresh
        assert cached.read(**args)==writer.read(**args)
        # A cached catalog is invalidated even if a same-size edit restores mtime.
        path=root/'catalogs'/(writer.edition()['catalog']+'.json')
        body=path.read_bytes(); stat=path.stat()
        path.write_bytes(body.replace(b'Stock',b'BROKE'))
        os.utime(path,ns=(stat.st_atime_ns,stat.st_mtime_ns))
        expect_error(lambda:cached.read(**args),HistoryUnavailable,'history_catalog_corrupt')
        path.write_bytes(body)
        assert cached.read(**args)==writer.read(**args)
        replacement=path.with_suffix('.next'); replacement.write_bytes(body)
        os.replace(replacement,path)
        assert cached.read(**args)==writer.read(**args)
        path.unlink()
        expect_error(lambda:cached.read(**args),FileNotFoundError)
        path.write_bytes(body)
        # Changed day metadata is checked again, not silently served from RAM.
        day_path=root/'objects'/(writer.edition(original)['days'][days[0]]+'.sqlite3')
        with closing(sqlite3.connect(day_path)) as conn,conn:
            meta=json.loads(conn.execute('SELECT payload FROM metadata').fetchone()[0]);meta['date']='2000-01-01'
            conn.execute('UPDATE metadata SET payload=?',(json.dumps(meta),))
        expect_error(lambda:cached.read(**args),HistoryUnavailable,'history_day_context_mismatch')
        # Cache budgets and failed mid-read identities do not retain values.
        small=HistoryReadCache(max_bytes=1)
        small.load(path,lambda:json.loads(body))
        assert small.retained_bytes==0 and not small._entries
        def racing():
            value=json.loads(body);path.write_bytes(body);return value
        expect_error(lambda:HistoryReadCache().load(path,racing),HistoryUnavailable,'history_object_changed_during_read')
        assert cache.retained_bytes<=cache.max_bytes
        # Parallel HTTP reads share one validated immutable value, not N parses.
        concurrent=HistoryReadCache();calls=[]
        def load():
            calls.append(1);time.sleep(.01);return json.loads(body)
        with ThreadPoolExecutor(max_workers=2) as pool:
            values=list(pool.map(lambda _:concurrent.load(path,load),range(2)))
        assert len(calls)==1 and values[0]==values[1]
        evict=HistoryReadCache(max_entries=1)
        other=root/'other.json';other.write_bytes(body)
        evict.load(path,lambda:json.loads(body));evict.load(other,lambda:json.loads(body))
        assert len(evict._entries)==1 and evict.retained_bytes<=evict.max_bytes
        print(json.dumps({"status":"pass","parity":True,"warm_catalog_and_metadata_reused":True,
            "current_and_pinned_editions":True,"in_place_replacement_deletion_and_day_corruption":True,
            "read_only":True,"bounded_memory":True,"parallel_single_decode":True}))


def benchmark():
    # Synthetic catalog close to production's reported 14.6 MB; timings are
    # local metadata transport costs, never claims about production latency.
    with TemporaryDirectory(prefix='history-cache-scale-') as directory:
        root=Path(directory); base=fixture(); prototype=base['rows']['SKU:7|stock']
        for i in range(26000):
            row=deepcopy(prototype); rid=f'SKU:{1000+i}|stock';row['row_id']=rid
            row['values']['scope_label']=[f'Товар {i}',f'Товар {i}']+['']*14
            base['rows'][rid]=row
        base['order']=list(base['rows'])
        root.mkdir(exist_ok=True);(root/'catalogs').mkdir()
        key=digest(base);path=root/'catalogs'/(key+'.json');path.write_bytes(_json(base))
        cache=HistoryReadCache(max_bytes=96*1024*1024);reader=HistoryStore(root,read_cache=cache)
        started=time.perf_counter();reader.read_catalog(key);cold=time.perf_counter()-started
        started=time.perf_counter();reader.read_catalog(key);warm=time.perf_counter()-started
        print(json.dumps({'synthetic_catalog_bytes':path.stat().st_size,'retained_bytes':cache.retained_bytes,
                          'cold_ms':round(cold*1000,2),'warm_ms':round(warm*1000,2)}))

if __name__=='__main__':
    main()
    if '--benchmark' in sys.argv: benchmark()
