#!/usr/bin/env python3
"""Read-only release readiness check for the guarded cleaner contour."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time
import urllib.error
import urllib.request

ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:sys.path.insert(0,str(ROOT))

from packages.application.storage_registry import StoreRegistry
from packages.application.search_cluster_cleaner_store import CleanerStore
from packages.application.business_data_write_barrier import barrier_status
from packages.application.search_cluster_cleaner_admission import process_identity
from packages.application.secondary_worker_release import CLEANER
from ci.loopback_listener_proof import owned_loopback_listener
from packages.contracts.search_cluster_cleaner import Account

ADMISSION=Path('/var/lib/wb-core/search-cluster-cleaner-admission')
LISTENER_BASE='http://127.0.0.1:8776'
SUMMARY_PATH='/v1/sheet-vitrina-v1/ads/keyword-cleaner/summary'


def _listener_ready(*, phase, deadline, sleep):
    while True:
        try:
            for url, expected in ((LISTENER_BASE+SUMMARY_PATH,401),(LISTENER_BASE+'/healthz',404)):
                remaining=deadline-time.monotonic()
                if remaining<=0:raise RuntimeError('cleaner listener not ready for '+phase)
                try:
                    with urllib.request.urlopen(url,timeout=min(3,remaining)) as response:code=response.status
                except urllib.error.HTTPError as exc:
                    code=exc.code
                    exc.close()
                if code!=expected:raise RuntimeError('cleaner listener or auth boundary mismatch')
            return
        except (urllib.error.URLError, ConnectionRefusedError, TimeoutError) as exc:
            reason=exc.reason if isinstance(exc,urllib.error.URLError) else exc
            if phase!='before_complete' or not isinstance(reason,(ConnectionRefusedError,TimeoutError)):
                raise
            remaining=deadline-time.monotonic()
            if remaining<=0:raise RuntimeError('cleaner listener not ready for '+phase) from exc
            sleep(min(0.5,remaining))


def check(*,phase:str,expected_sha:str,runtime_dir:Path,admission_dir:Path=ADMISSION,
          app_dir:Path=ROOT,timeout_seconds:float=25,sleep=time.sleep) -> dict:
    if phase not in {'before_complete','after_complete'}:raise ValueError('invalid phase')
    deadline=time.monotonic()+timeout_seconds
    def check_deployment():
        marker=(app_dir/'.wb-core-runtime-sha').read_text(encoding='utf-8').strip()
        deployment=json.loads((app_dir/'.wb-core-deploy.json').read_text(encoding='utf-8'))
        if marker!=expected_sha or deployment.get('commit')!=expected_sha or deployment.get('deployment_complete') is not (phase=='after_complete'):
            raise RuntimeError('cleaner release SHA or deployment phase mismatch')
    check_deployment()
    # The narrow listener must exist, preserve the same auth boundary, and
    # reject an unrelated path. No session cookie or WB token is used.
    store = CleanerStore(StoreRegistry(runtime_dir), admission_dir=admission_dir)
    separated = store.separated
    systemd = None
    if separated:
        from apps.secondary_worker_deploy import unit_state
        systemd = unit_state(CLEANER)
    inactive = systemd is not None and systemd['ActiveState'] == 'inactive'
    if not inactive:
        _listener_ready(phase=phase,deadline=deadline,sleep=sleep)
    check_deployment()  # Startup waiting cannot retain an earlier SHA/phase proof.
    config=json.loads((admission_dir/'stage-e-config.json').read_text(encoding='utf-8'))
    account=Account(config['seller_id'],config['account_scope']).key
    if time.monotonic() >= deadline:
        raise RuntimeError('cleaner worker not ready for ' + phase)
    with store.read() as conn:
        if store.separated != separated:
            raise RuntimeError('cleaner owner changed during probe')
        conn.execute('PRAGMA query_only=ON')
        if not conn.in_transaction:
            conn.execute('BEGIN')
        row=conn.execute('SELECT generation,enabled,baseline_ready,restore_hold,transport_enabled FROM cleaner_settings WHERE account=?',(account,)).fetchone()
        schedule_table=conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cleaner_daily_schedules'").fetchone()
        scheduled=conn.execute('SELECT count(*) FROM cleaner_daily_schedules WHERE account=? AND enabled=1',(account,)).fetchone()[0] if schedule_table else 0
    if not row or row['generation'] != config['generation'] or row['enabled']!=0 or row['baseline_ready']!=1 or row['restore_hold']!=1 or row['transport_enabled']!=0:
        raise RuntimeError('manual-only cleaner setting mismatch')
    settings = dict(settings_source='dedicated' if separated else 'operational', generation=row['generation'],
                    daily_enabled_count=scheduled, schedule='configured' if scheduled else 'off')
    if inactive:
        check_deployment()
        if unit_state(CLEANER) != systemd:
            raise RuntimeError('inactive cleaner changed during probe')
        return dict(ok=True, phase=phase, sha=expected_sha, worker='inactive', **settings)
    accepted={'ready','busy','waiting_wb'} if phase=='after_complete' else {'armed'}
    if phase == 'after_complete':
        held = barrier_status(runtime_dir)
        if held['active']:
            if held['phase'] != 'held' or held['hold_confirmed'] is not True:
                raise RuntimeError('cleaner maintenance barrier unconfirmed')
            accepted = {'maintenance'}

    while True:
        if time.monotonic()>=deadline:raise RuntimeError('cleaner worker not ready for '+phase)
        try:
            health=json.loads((admission_dir/'self-service-worker-health.json').read_text(encoding='utf-8'))
            pid=health.get('pid')
            if type(pid) is int and pid>0:os.kill(pid,0)
            else:raise ValueError('worker PID unavailable')
            owner_matches = health.get('service_owner', False) is separated
            if separated:
                parent = int(systemd['MainPID'])
                startup = json.loads((runtime_dir / ('.startup-' + CLEANER + '.json')).read_text())
                owner_matches = (owner_matches
                                 and startup == dict(pid=parent, sha=expected_sha, invocation=systemd['InvocationID'])
                                 and health.get('identity') == process_identity(pid)
                                 and health.get('supervisor_identity') == process_identity(parent)
                                 and owned_loopback_listener(parent, 8776) and unit_state(CLEANER) == systemd)
            if owner_matches and health.get('state') in accepted and 0 <= time.time()-float(health.get('updated_at') or 0)<10:
                check_deployment()
                return dict(ok=True,phase=phase,sha=expected_sha,listener='auth_protected',worker=health['state'],
                            **settings)
        except (OSError,ValueError,TypeError):pass
        if time.monotonic()>=deadline:raise RuntimeError('cleaner worker not ready for '+phase)
        sleep(min(0.5,max(0,deadline-time.monotonic())))


def main() -> None:
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--phase',choices=('before_complete','after_complete'),required=True)
    parser.add_argument('--expected-sha',required=True)
    parser.add_argument('--runtime-dir',type=Path,required=True)
    parser.add_argument('--admission-dir',type=Path,default=ADMISSION)
    args=parser.parse_args()
    print(json.dumps(check(phase=args.phase,expected_sha=args.expected_sha,runtime_dir=args.runtime_dir,admission_dir=args.admission_dir),sort_keys=True))


if __name__=='__main__':
    from packages.procedure_journal import cli_scope

    with cli_scope("search_cluster_cleaner_release_probe"):
        main()
