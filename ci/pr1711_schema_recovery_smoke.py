"""Offline isolated restore, source drift and one-shot tests for 1711."""
from pathlib import Path
from unittest.mock import patch
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from ci import pr1711_schema_recovery as r
from apps import wb_autoanswers_activation as a
from packages.application import root_storage_policy as policy


class Proof(unittest.TestCase):
    def test_registry(self):
        cfg=r.profile(policy)
        self.assertEqual(policy.storage_destination_root('autoanswers_first_schema',
            relative_root=r.DIRECTORY, policy=cfg),r.BACKUPS/r.DIRECTORY)
        with self.assertRaises(RuntimeError):
            r.add_root(b'changed')

    def test_restore(self):
        with tempfile.TemporaryDirectory() as d:
            state=Path(d).resolve()
            backup=state/'backups'
            v11=backup/'wb_autoanswers_schema_v11'
            v11.mkdir(parents=True)
            db=state/'wb_autoanswers_runtime.sqlite3'
            with sqlite3.connect(db) as c:
                c.execute('create table isolated(id integer)')
            c.close()
            (state/'registry_upload_runtime.sqlite3').write_bytes(b'wrong source')
            old=v11/r.ORIGINAL
            subprocess.run(['zstd','-q','-o',str(old),str(db)],check=True)
            manifest=v11/(old.name+'.manifest.json')
            digest=a._sha256_file(db)
            manifest.write_text(json.dumps(dict(snapshot_sha256=digest)))
            pair={f.name:a._sha256_file(f) for f in (old,manifest)}
            with patch.multiple(r, STATE=state, BACKUPS=backup, V11=v11, DB=db, PAIR=pair,
                                RETAIN=state/'retained'), patch.object(r,'admission'), patch.object(
                                    policy,'admit_root_write'):
                r.backup_v12(policy,{},a,dict(source_sha256=digest))
                r.verified_pair(r.RETAIN)
                self.assertEqual(a._verified_compressed_schema_backup_status(state,verify_bytes=True)
                                 ['snapshot_sha256'],'sha256:'+digest)
                with self.assertRaises(RuntimeError):
                    r.backup_v12(policy,{},a,dict(source_sha256=digest))
            claim=state/'claim'
            r.durable(claim,dict(test=1))
            with self.assertRaises(FileExistsError):
                r.durable(claim,dict(test=2))


if __name__=='__main__':
    unittest.main()
