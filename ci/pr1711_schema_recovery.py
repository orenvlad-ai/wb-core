"""Exact local recovery of PR1711's interrupted prepare-deploy. No sync or completion."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
MERGE = '16b47f864a9ae8bca809450d9483558e1c329003'
OP = 'release-v3-c733744f1b5489d4323f765da751fcc7'
TARGET = 'artifacts/registry_upload_http_entrypoint/input/hosted_runtime_target__europe_api.json'
FAILURE = '934ee5e4fc4a08a244abcb36530d6dd386393d1e63f928c0420eeadbb53fa613'
START = '# BEGIN SERVER PROFILE'
# BEGIN SERVER PROFILE
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

APP = Path('/opt/wb-core-runtime/app')
STATE = Path('/opt/wb-core-runtime/state')
OWNER = 'sha256:f9eddd7d1fee985469b4498b8274b4125b1fcd6f770e2e102c24c939499e7e7d'
BASELINE = 'sha256:9e6282bdc1562214455745f97f2acb3d66f551d90646adadc1067bf59fb4694a'
META = '9008b41af7c35161a9a6496eb7df584f9af923b8312a66e8b6638bd3a1dd568b'
BEFORE = 'b3663a372d9cf236eb86bb30963a64419fbf47ee0001282cbbfe84a77f023b01'
OLD = 'e17d2ef770daef2cc9b733e24ff897450e7e9f2683379a0e968e2f2395ed2bce'
NEW = '17d5ff150a3ea25835adfa928f24fdb5972b9e03de182a8ab673d2898561f711'
CLAIM = STATE / '.pr1711-prepare-claim.json'
DONE = STATE / '.pr1711-prepare-result.json'
BACKUPS = STATE / 'backups'
DIRECTORY = 'wb_autoanswers_schema_v12'
DB = STATE / 'wb_autoanswers_runtime.sqlite3'


def require(ok, why):
    if not ok:
        raise RuntimeError(why)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':')).encode()


def add_root(original):
    require(sha(original) == OLD, 'storage-registry-drift')
    candidate = original.replace(b'"wb_autoanswers_schema_v11"]',
                                 b'"wb_autoanswers_schema_v11","wb_autoanswers_schema_v12"]')
    require(sha(candidate) == NEW, 'storage-profile-drift')
    return candidate


def durable(path, obj):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as f:
        f.write(canonical(obj))
        f.flush()
        os.fsync(f.fileno())
    fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def inventory(path):
    require(path.is_file() and not path.is_symlink(), 'database-path')
    for suffix in ('-wal', '-journal'):
        side = Path(str(path) + suffix)
        require(not side.is_symlink() and (not side.exists() or side.stat().st_size == 0), 'journal-active')
    with sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True) as con:
        con.execute('PRAGMA query_only=ON')
        versions = [r[0] for r in con.execute(
            'select version from sheet_vitrina_v1_wb_autoanswers_schema_migrations order by version')]
        settings = con.execute('select master_enabled,mode,policy_version,hourly_cap_usd,daily_cap_usd,'
                               'monthly_cap_usd,max_reservation_per_review_usd from '
                               'sheet_vitrina_v1_wb_autoanswers_settings where singleton=1').fetchone()
        rows = [con.execute('select count(*) from sheet_vitrina_v1_wb_' + table).fetchone()[0]
                for table in ('autoanswer_jobs', 'publication_jobs', 'feedbacks')]
    return dict(versions=versions, settings=list(settings), rows=rows)


def prestate():
    from packages.application import business_data_deploy_protection as deploy
    from packages.application import business_data_maintenance_pause as pause
    from apps.business_data_maintenance import SystemdClient
    owner = deploy.require_owner(STATE, OP, MERGE)
    require(owner['fingerprint'] == OWNER and owner['baseline_fingerprint'] == BASELINE and
            owner['window_id'] == 'wbc0268-1711-astra-20261212', 'owner-drift')
    require((APP/'.wb-core-runtime-sha').read_text().strip() == MERGE and
            sha((APP/'.wb-core-deploy.json').read_bytes()) == META, 'deployment-drift')
    folder = STATE/'.secondary-worker-releases'/sha((OP + '/' + MERGE).encode())
    require(sorted(x.name for x in folder.iterdir()) == ['before.json']
            and sha((folder/'before.json').read_bytes()) == BEFORE, 'secondary-worker-drift')
    # Registry cannot serve HTTP until this schema exists. Admission and the
    # confirmed barrier stay closed. Verify all independent writer exclusions.
    system = SystemdClient()
    pause._discover(system)
    for name, unit in pause._units(system).items():
        if name.endswith('.timer'):
            require(unit['is_active'] == 'inactive' and unit['is_enabled'] == 'disabled', 'timer-live')
        else:
            require(unit['is_active'] in ('inactive', 'failed') and
                    not int(unit['properties'].get('MainPID') or 0), 'worker-live')
    require(not pause._writer_processes(), 'writer-live')
    require(not (BACKUPS/DIRECTORY).exists() and not (BACKUPS/DIRECTORY).is_symlink(), 'prior-backup')
    require(BACKUPS.is_mount() and shutil.disk_usage(BACKUPS).free >
            (STATE/'registry_upload_runtime.sqlite3').stat().st_size + 16 * 1024**3, 'backup-headroom')
    inv = inventory(DB)
    require(inv['versions'] == list(range(1, 12)) and inv['settings'] ==
            [1, 'auto_all', 'owner-policy-2026-08-08-v5', '5.00000000', '25.00000000',
             '500.00000000', '0.10'], 'schema-or-settings-drift')
    require((DB.stat().st_ino, DB.stat().st_size, int(DB.stat().st_mtime)) ==
            (840670, 3363127296, 1797082376), 'source-identity')
    require(not DONE.exists() and not DONE.is_symlink(), 'already-finished')
    return dict(owner=owner, metadata= META, inventory=inv, policy=NEW, source_bytes=DB.stat().st_size,
                secondary=BEFORE, release_run=48980589118, gate=48980420779, stage='prepare-deploy')


V11 = BACKUPS/'wb_autoanswers_schema_v11'
RETAIN = STATE/'.wb_autoanswers_capacity_recovery'/'pr1711-v11'
ORIGINAL = 'registry_upload_runtime__pre_autoanswers_v11__20261009T182140Z__f8bf6967.sqlite3.zst'
PAIR = {ORIGINAL: '8e93e65889a931ee40d7b21261e8877f97b62ba225e3e5ebbbd006f77547bdf1',
        ORIGINAL+'.manifest.json': 'd838a4c3f14d22c4a41533c99dfd7f5836dffe969c999c173ce4bc2a0ccd48bc'}
SERVICE = 'wb-core-registry-http.service'
LIMIT = 300 * 1024**2


def verified_pair(folder):
    require(not folder.is_symlink() and folder.resolve() == folder and
            set(p.name for p in folder.iterdir()) == set(PAIR), 'v11-set-changed')
    for name, checksum in PAIR.items():
        p = folder/name
        require(p.is_file() and not p.is_symlink() and p.stat().st_nlink == 1 and
                sha(p.read_bytes()) == checksum, 'v11-evidence-changed')


def profile(policy):
    original = policy.DEFAULT_POLICY_PATH.read_bytes()
    # No installed policy change. Register just the new schema and the exact
    # relocation of its predecessor. Keep both configured filesystem floors.
    cfg = policy.load_policy()
    old = policy.storage_producer_policy('autoanswers_first_schema', policy=cfg)
    require(DIRECTORY not in old['relative_roots'], 'unexpected-root')
    cfg['storage_registry']['producers'] = [
        dict(v, relative_roots=v['relative_roots']+[DIRECTORY])
        if v['owner']=='autoanswers_first_schema' else v for v in cfg['storage_registry']['producers']]
    cfg['storage_registry']['producers'].append(dict(
        owner='autoanswers_schema_recovery', current=True, data_class='full_copy', destination_role='root',
        relative_roots=[str(RETAIN.relative_to('/'))], lifecycle_policy='verified_compressed_evidence',
        capacity_mode='root_stage_0_normal', max_single_write_bytes=192*1024**2))
    require(sha(add_root(original)) == NEW, 'input-drift')
    policy._validate_storage_registry(cfg)
    require(policy.storage_destination_root('autoanswers_first_schema', relative_root=DIRECTORY,
            policy=cfg) == BACKUPS/DIRECTORY and policy.storage_destination_root(
                'autoanswers_schema_recovery', policy=cfg) == RETAIN, 'storage-path')
    return cfg


def flush(folder):
    fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def admission(policy, cfg):
    verified_pair(V11)
    require(not RETAIN.exists() and not RETAIN.is_symlink() and RETAIN.parent.is_dir(), 'v11-target')
    policy.admit_root_write(owner='autoanswers_schema_recovery', destination=RETAIN/ORIGINAL,
                            predicted_output_bytes=192*1024**2, policy=cfg)
    reserve = policy._required_reserve_bytes('backup',cfg,destination_path=BACKUPS)
    available = shutil.disk_usage(BACKUPS).free
    require(available >= reserve > 0 and available + (V11/ORIGINAL).stat().st_size >= reserve+LIMIT,
            'backup-reserve')
    return reserve


def backup_v12(policy, cfg, a, before):
    import datetime
    verified_pair(V11)
    require(a._zstd_decompressed_sha256(V11/ORIGINAL) ==
            json.loads((V11/(ORIGINAL+'.manifest.json')).read_text())['snapshot_sha256'], 'v11-restore')
    admission(policy, cfg)
    RETAIN.mkdir(mode=0o700)
    flush(RETAIN.parent)
    for name in PAIR:
        with (V11/name).open('rb') as src, (RETAIN/name).open('xb') as dst:
            os.fchmod(dst.fileno(), 0o600)
            shutil.copyfileobj(src, dst)
            dst.flush()
            os.fsync(dst.fileno())
    flush(RETAIN)
    verified_pair(RETAIN)
    verified_pair(V11)
    durable(STATE/'.pr1711-v11-location.json', dict(from_dir=str(V11), to_dir=str(RETAIN), hashes=PAIR))
    # Exact old bytes and manifest remain durably recoverable together.
    for name in PAIR:
        (V11/name).unlink()
    flush(V11)
    dest = BACKUPS/DIRECTORY
    archive = dest/'registry_upload_runtime__pre_autoanswers_v12__streamed.sqlite3.zst'
    policy.admit_root_write(owner='autoanswers_first_schema', destination=archive,
                            predicted_output_bytes=LIMIT, policy=cfg)
    dest.mkdir(mode=0o700)
    flush(BACKUPS)
    with a._exclusive_checkpointed_main_file(DB) as snap:
        require(a._sha256_file(DB) == before['source_sha256'] and snap['integrity_check']=='ok', 'db-drift')
        with archive.open('xb') as dst:
            os.fchmod(dst.fileno(), 0o600)
            with subprocess.Popen(['zstd','-q','-T2','-3','-c',str(DB)], stdout=subprocess.PIPE) as proc:
                while block := proc.stdout.read(1024**2):
                    if dst.tell()+len(block)>LIMIT-1024**2:
                        proc.kill()
                        raise RuntimeError('compressed-size')
                    dst.write(block)
                require(proc.wait()==0, 'zstd')
            dst.flush()
            os.fsync(dst.fileno())
        require(a._zstd_decompressed_sha256(archive)==before['source_sha256'], 'restore-proof')
        durable(archive.with_suffix('.zst.manifest.json'), dict(
            contract=a.COMPRESSED_SCHEMA_BACKUP_CONTRACT, schema_version=12,
            created_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
            snapshot_filename=archive.stem, snapshot_size=DB.stat().st_size,
            snapshot_sha256=before['source_sha256'], source_database=DB.name,
            compressed_filename=archive.name, compressed_size=archive.stat().st_size,
            compressed_sha256=a._sha256_file(archive), sqlite_integrity_check='ok',
            restore_command=f'zstd --decompress --stdout {archive.name} > {archive.stem}',
            replaces_legacy_autoanswers_backup=None, snapshot_method='exclusive_lock_checkpoint_stream',
            wal_checkpoint=list(snap['wal_checkpoint'])))
    check = a._verified_compressed_schema_backup_status(STATE,verify_bytes=True)
    require(check['count']==1 and check['snapshot_sha256']=='sha256:'+before['source_sha256'], 'v12-restore')


def service():
    output=subprocess.check_output(['systemctl','show',SERVICE,'--property=ActiveState,MainPID,UnitFileState,Result,SubState,NRestarts'],text=True)
    return dict(line.split('=',1) for line in output.splitlines())


def prepare(a, deploy, policy, cfg, before):
    from apps.supplier_financial_source_migration import run as migrate
    require(os.environ['WB_AUTOANSWERS_FORCE_OFF']=='true' and a.SCHEMA_VERSION==12, 'force-off')
    # The original failure is also the registry startup failure. A normal
    # quiesce expects healthy status, which this restarting unit cannot promise.
    subprocess.run(['systemctl','stop',SERVICE],check=True,timeout=120)
    migration_verified=False
    try:
        state=service()
        require(state['ActiveState']=='inactive' and state['MainPID']=='0', 'registry-live')
        with a._schema_preparation_lock(STATE), a._capacity_heartbeat():
            require(dict(prestate(),source_sha256=before['source_sha256'],reserve=before['reserve'])==before,
                    'quiesced-drift')
            backup_v12(policy,cfg,a,before)
            deploy.require_owner(STATE,OP,MERGE)
            require(service()['MainPID']=='0', 'registry-restarted')
            a._prepare_backup_capacity(STATE)
            repo=a.AutoanswersRepository(runtime_dir=STATE,schema_lock_held=True)
            financial=migrate(action='apply',runtime_dir=STATE)
            dependencies=a._dependency_status(verify_boundary=True)
            status=repo.operational_status()
            require(12 in {int(s['version']) for s in status['schema_migrations']},'migration')
            backup=repo.verified_schema_backup_status()
            require(backup.get('snapshot_sha256')=='sha256:'+before['source_sha256'] and
                    backup['integrity_check']=='ok' and backup['count']==1, 'restore-drift')
            require(dependencies['frozen_boundary_verified'] is True, 'dependencies')
            deploy.require_owner(STATE,OP,MERGE)
            migration_verified=True
            return backup,sha(canonical(financial)),dependencies['frozen_boundary_verified']
    finally:
        # Registry startup itself may attempt DDL. Never let it take over
        # the migration if this exact prepare was interrupted.
        if migration_verified:
            subprocess.run(['systemctl','start',SERVICE],check=True,timeout=120)


def run_remote(action, fingerprint):
    from packages.application import business_data_deploy_protection as deploy
    from packages.application import root_storage_policy as policy
    from apps import wb_autoanswers_activation as activation
    require(Path.cwd() == APP and policy.DEFAULT_POLICY_PATH.resolve().is_relative_to(APP), 'app')
    if action == 'readback' or CLAIM.exists():
        return dict(status='readback-only', owner=deploy.load(STATE),service=service(),
                    schema=activation._pre_migration_safety(STATE),
                    backup=activation._verified_compressed_schema_backup_status(STATE,verify_bytes=True),
                    claim=json.loads(CLAIM.read_text()) if CLAIM.exists() else None,
                    result=json.loads(DONE.read_text()) if DONE.exists() else None)
    before=prestate()
    cfg=profile(policy)
    before['reserve']=admission(policy,cfg)
    before['source_sha256']=activation._sha256_file(DB)
    require(before['source_sha256']=='6b47c9d493d13a6550718ed1c094b64860711d8042ca673b6a7ac1f18e5a1b54','source-drift')
    expected=sha(canonical(before))
    unit=service()
    require(unit['UnitFileState']=='enabled' and int(unit['NRestarts'])>0 and
            unit['ActiveState'] in ('activating','active'), 'registry-owner-changed')
    if action=='preview':
        return dict(status='preview', fingerprint=expected,prestate=before,retain=str(RETAIN))
    require(action=='apply' and expected==fingerprint, 'preview-changed')
    os.environ.update(WB_CORE_RELEASE_OPERATION_ID=OP,WB_AUTOANSWERS_FORCE_OFF='true',
                      WB_AUTOANSWERS_DEPLOY_SERVICE_QUIESCE='true')
    deploy.start(STATE,OP,MERGE,recovery=True)
    with deploy._locked(STATE):
        deploy.require_owner(STATE,OP,MERGE)
        durable(CLAIM, dict(operation=OP,fingerprint=expected,**before))
    backup,finance_hash,dependencies=prepare(activation,deploy,policy,cfg,before)
    require(sha(policy.DEFAULT_POLICY_PATH.read_bytes())==OLD and
            deploy.require_owner(STATE,OP,MERGE)['fingerprint']==OWNER, 'source-owner-drift')
    proof=dict(status='prepared', operation=OP, fingerprint=expected,metadata=META, backup=backup,
               pre_migration=before['inventory'], policy=NEW, finance_receipt_sha256=finance_hash,
               dependencies=dependencies, retained=str(RETAIN))
    durable(DONE,proof)
    return proof


# END SERVER PROFILE
def main():
    p = argparse.ArgumentParser()
    p.add_argument('action', choices=['preview', 'apply', 'readback'])
    p.add_argument('--fingerprint')
    p.add_argument('--failure', type=Path, required=True)
    p.add_argument('--target', type=Path, required=True)
    args = p.parse_args()
    require(sha(args.failure.read_bytes()) == FAILURE, 'original-log-and-receipt')
    require(args.target.resolve() == (ROOT/TARGET).resolve() and sha(args.target.read_bytes()) ==
            '838f5eca1c95170aa8a02a2e723b8a3e4dd6fa7a3b5839473b79c7f8a1699e1f', 'target-drift')
    sys.path.insert(0, str(ROOT))
    from apps import registry_upload_http_entrypoint_hosted_runtime as hosted
    target = hosted.load_hosted_runtime_target(args.target)
    require(target.ssh_destination == 'wb-core-eu-root' and target.target_dir == str(APP)
            and target.runtime_env['REGISTRY_UPLOAD_RUNTIME_DIR'] == str(STATE), 'target')
    if args.action == 'apply':
        hosted._ensure_target_allows_mutation(target, action='deploy', dry_run=False)
        def git(*args):
            return subprocess.check_output(['git', *args], cwd=ROOT, text=True).strip()
        require(not git('status', '--porcelain', '--untracked-files=no') and git('rev-parse', 'HEAD^') == MERGE and
                git('ls-remote', 'origin', 'refs/heads/main').split()[0] == git('rev-parse','HEAD') and
                all(x.startswith(('ci/', 'docs/')) for x in git('diff','--name-only', MERGE, 'HEAD').splitlines()),
                'requires-clean-reviewed-recovery-main')
    source = Path(__file__).read_text().split('\n'+START+'\n')[1].split('# END SERVER PROFILE')[0]
    code = f'MERGE={MERGE!r}\nOP={OP!r}\n' + source
    code += f'\nprint(json.dumps(run_remote({args.action!r},{args.fingerprint!r}),sort_keys=True))\n'
    cmd = hosted._remote_shell_command(target, 'cd /opt/wb-core-runtime/app && python3 -B -')
    subprocess.run(cmd, input=code, text=True, check=True, timeout=1200)


if __name__ == '__main__':
    main()
