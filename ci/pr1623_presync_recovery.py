"""Exact storage refusals share one continuation before owner start/sync.

The canonical adapter, from the admitted immutable merge, owns every deploy
stage. A durable recovery claim permits one invocation; uncertainty is readback
only. This is deliberately not a generic deploy retry facility.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import textwrap

from ci import post_merge_release_recovery as r

RUN = 45470334066
PREVIOUS = '336345e6c9b08f6c2741523aa066f93c485a2f6e'
PROFILE = dict(pull_request=1623, gate_run_id=45468017296,
    base_sha='3ed6024fb661f8cc295529673eb4cd84296761de',
    head_sha='2e9a925433e8d8ffd249e3e55dd122c0a74d68f8',
    merge_sha='48aba616911767c1c9410d013f59cfbe258ce4c8',
    operation_id='release-v3-3d39b2cc0010ab71718b7e1fc93e214f')
WINDOW = 'wbc0201-inventory-history-repair-20261124'
BASELINE = 'sha256:ccf821568b4f2a529cbe6e7df5343178da7fb5c9f659bba44268de4927b775d0'
OWNER = 'sha256:8a0216040d13722ee4a5984a85bab2d451d7577fb1f4db653a8b9ec5c7a7c587'
TARGET_RELATIVE = 'artifacts/registry_upload_http_entrypoint/input/hosted_runtime_target__europe_api.json'
CODE_PATHS = (*r.RUNTIME_GUARD_PATHS,
    'apps/root_storage_policy.py',
    'packages/application/business_data_deploy_protection.py',
    'packages/application/business_data_maintenance_pause.py',
    'packages/application/business_data_held_formula.py',
    'packages/application/business_data_formula_resume.py',
    'packages/application/business_data_write_barrier.py')


def require(condition, reason):
    if not condition:
        raise r.RecoveryError('pr1623-presync-' + reason)


# Closed immutable receipts only. They share the same proven unentered stage,
# canonical deploy, owner/CAS guards and one durable recovery claim.
PRESYNC_PROFILES = {
    53211290872: dict(RUN=53211290872,
        PREVIOUS='a845a6fa911869210acad65685d29a61cc2e6fc5',
        PROFILE=dict(pull_request=1811, gate_run_id=53210487524,
            base_sha='a845a6fa911869210acad65685d29a61cc2e6fc5',
            head_sha='743625785acb324a1d150218f75a49d7bd527d06',
            merge_sha='8d773b1b046a5a18af7a2a6b19b7b45f9340fe20',
            operation_id='release-v3-fd9fa0c70added1b6df45761bb5ee839'),
        WINDOW='wbc0332-1811-53170426749',
        BASELINE='sha256:80a855e6a1bdd1e57e935daa62fe378fb886ed754961deff5bba7cf3d806a42c',
        OWNER='sha256:673ec2ebc190c47aa07d829c6956f75ad3b450864974d806bae204cac3142f44',
        CASE='pr1811-proven-unentered-presync',
        PLAN='c0208b46865dea1b202a8fd19170f76c01443725b6601269fb6e2f31c5b072a3',
        AVAILABLE=67968827392, RESERVE=68121808896, ROLE='backup', ADAPTER_LINE=1230),
    47289240476: dict(RUN=47289240476,
        PREVIOUS='4128edf47bce07397e7e4a284e5176b6476b7ba2',
        PROFILE=dict(pull_request=1679, gate_run_id=47287435674,
            base_sha='4128edf47bce07397e7e4a284e5176b6476b7ba2',
            head_sha='e43aa569c5f88a6cee49d7a9c0df515964270746',
            merge_sha='037b2446a4b54490794cdc07fe2d41436cf93250',
            operation_id='release-v3-2223ac9a87eb982700d713ba8fb0c75e'),
        WINDOW='wbc0243-pr1679-rating-trend',
        BASELINE='sha256:1b70ab6c04211c8c18a8915b12e80a8a4c6f366571ef1961622cc9f25caf7673',
        OWNER='sha256:3acf5d65a0b23ba5b33e755557b2a26b67792bd120ec3bffedcb0a54c5b3ccef',
        CASE='pr1679-proven-unentered-presync',
        PLAN='c9e78aada843ab751d86b9a35cfe35c06da4c9b5ff40c5c8fbf6332999494425',
        AVAILABLE=62381674496, RESERVE=62453522432, ROLE='backup', ADAPTER_LINE=1209),
    47056466695: dict(RUN=47056466695,
        PREVIOUS='4856b20316ad7562aeb7dee742b16ee454bcb5cd',
        PROFILE=dict(pull_request=1672, gate_run_id=47054159675,
            base_sha='4856b20316ad7562aeb7dee742b16ee454bcb5cd',
            head_sha='ee957dd6a80f194a8b712cc6a684329a8e361a5b',
            merge_sha='d9576b3f1b26ceb9ed0529f77e5370d7ed798c13',
            operation_id='release-v3-ac55bd63166cc2a994e2e8fba6c9753e'),
        WINDOW='wbc0232-pr1672-card-retry',
        BASELINE='sha256:57ce868e51be4659486d501860d7ec124f36cb35a7356923896177da31327322',
        OWNER='sha256:b44a8b4d96fc8f5503369bc445ace0544779491df2967df3cf91f675edfdc3be',
        CASE='pr1672-proven-unentered-presync',
        PLAN='9d0fb472e8ec9be456f447c3733542dbfac519afc297c277e3f9d4649136f01d',
        AVAILABLE=62203097088, RESERVE=62293573632, ROLE='backup', ADAPTER_LINE=1209),
    46873618315: dict(RUN=46873618315,
        PREVIOUS='e71a64f5482d4624d6eabf1f7613c994d5a9ab35',
        PROFILE=dict(pull_request=1665, gate_run_id=46857846209,
            base_sha='e71a64f5482d4624d6eabf1f7613c994d5a9ab35',
            head_sha='0f2403ec2225c6025ed7f1a8fd12a2b2eb38ba82',
            merge_sha='59b05b76a6cf8d7c0d626295ffb573953780caf7',
            operation_id='release-v3-034915702ff009508c31cfacfc961308'),
        WINDOW='wbc0208-20261202-metrics',
        BASELINE='sha256:9c8224c32962d2a877227914692afc33b703fec29e398bccfc443e3f2c35fe0a',
        OWNER='sha256:065124ebeb8329da7119d7e8a48fca8de15a73c0961b500ae09d9b74b87eb013',
        CASE='pr1665-proven-unentered-presync',
        PLAN='a2474500e9d9f55cfd3b72246af84032e46977006c687b260a3a4eb60bbebcef',
        AVAILABLE=62154997760, RESERVE=62183342080, ROLE='backup', ADAPTER_LINE=1209),
    RUN: dict(RUN=RUN, PREVIOUS=PREVIOUS, PROFILE=PROFILE, WINDOW=WINDOW,
        BASELINE=BASELINE, OWNER=OWNER, CASE='pr1623-proven-unentered-presync',
        PLAN='5b822bd7be1fa9b30384e72fb16278cdad4f19d03826c43776d96e57181019e7',
        AVAILABLE=26385899520, RESERVE=26843545600, ROLE='root'),
    45514713724: dict(RUN=45514713724,
        PREVIOUS='48aba616911767c1c9410d013f59cfbe258ce4c8',
        PROFILE=dict(pull_request=1626, gate_run_id=45512517259,
            base_sha='14fde619f61bc466a49f200dce8791d91383c0cf',
            head_sha='fbfbf2e0659db920e03c3b0b1459cac7cae1b7f0',
            merge_sha='a7fa3b894c18fc46d96883d0493a60d49f5c7e3a',
            operation_id='release-v3-63b81852c1d07b3f1b83c45411ecd2d7'),
        WINDOW='wbc0201-supplier-history-ready-pin-repair-20261125',
        BASELINE='sha256:9d6f60aae1236e07f1fd5ad5aa25e15f95e76940ca11de8db2c8a02efa49dc13',
        OWNER='sha256:92345ebe380870e163c99ec6a2f4d6167b1f99646b7ae49cc096e675748e356a',
        CASE='pr1626-proven-unentered-presync',
        PLAN='329c83aa1160aac8cfed74031593fe1e927f3a3c7d7fc48fbecb2aabe2f8e2a5',
        AVAILABLE=58428649472, RESERVE=59018551296, ROLE='backup'),
    45797154129: dict(RUN=45797154129,
        PREVIOUS='44f0a9966833350b807818489b809528ed781089',
        PROFILE=dict(pull_request=1635, gate_run_id=45771933233,
            base_sha='c009360f35b64200dfa4bcb811f4417a39a5bc95',
            head_sha='f711cc112ae600d4848d87e451423b8ceed44cb3',
            merge_sha='3d794cb301a7d0a1eeebf0ff67d53e91de922623',
            operation_id='release-v3-59a3e6acfff3721c8acd4849fde28db1'),
        WINDOW='wbc-history-pr1635-f711cc11-20261126',
        BASELINE='sha256:e11085772368a5b39667e0f43a6dfdfdbb463e157f2b861d024edaf046da3c12',
        OWNER='sha256:a038001cf6296053ebcc8377be27ad1b5b4bf14e2b4312ca3bf178346e0603df',
        CASE='pr1635-proven-unentered-presync',
        PLAN='0ea16772665218453671aeada850f7cf86009ba27cb832800d759d10bac27ee4',
        AVAILABLE=60424671232, RESERVE=60811292672, ROLE='backup'),
    46611740739: dict(RUN=46611740739,
        PREVIOUS='22ad56909a5fbca9cbdbec625d558a440f0b9def',
        PROFILE=dict(pull_request=1656, gate_run_id=46610160995,
            base_sha='22ad56909a5fbca9cbdbec625d558a440f0b9def',
            head_sha='65e9757208fbc4a912224f0f7253bfdabd49ce41',
            merge_sha='eb9e823578992d9bc266342c08114bf3ead1656b',
            operation_id='release-v3-70d8880d672edcfde9eeb09baa53ebc4'),
        WINDOW='wbc0212-fbw-identity-20261201',
        BASELINE='sha256:b767e28474cc3ed34ef54cfc56835c75c499f90a41bd3f339e8ef48fd17be9d9',
        OWNER='sha256:d3c0b2f87ed2e63f2af4ad1b8dfcdc13ce61b61c640e40212dfdf8d21d460b04',
        CASE='pr1656-proven-unentered-presync',
        PLAN='931716e19f0ad35724d32004107f17782498d44ed551245eab2e25b2d38f0949',
        AVAILABLE=26787061760, RESERVE=26843545600, ROLE='root', ADAPTER_LINE=1209),
    46407514675: dict(RUN=46407514675,
        PREVIOUS='23caaed75571774164110b43dc81a39aa4b9b4c1',
        PROFILE=dict(pull_request=1648, gate_run_id=46402175817,
            base_sha='c056da7d4789591c6be591bcc8a2ec3f25ed6295',
            head_sha='1b5f78f12113e8ba0669d08bd6c0b9a44973ca27',
            merge_sha='b9a71dca5e5aae8e012341d45f1f040017cfe898',
            operation_id='release-v3-e729c660c32cbf1b8b8d3bc6dceabe29'),
        WINDOW='wbc0224-rating-20261130',
        BASELINE='sha256:d356205c4ee705cd1d29c5b43a2f59c673635cf6f9d742d10e4497e6d0d42112',
        OWNER='sha256:eb5b993b62f3f72d979556b81858f97db2a0f647fe1b00bc0a86a697f3267471',
        CASE='pr1648-proven-unentered-presync',
        PLAN='62971ce0188c9e5e5065e4194375ea275b05a7da96c1697975daceeb75715920',
        AVAILABLE=61575442432, RESERVE=61892595712, ROLE='backup', ADAPTER_LINE=1209,
        # Only the already merged exact optional rating-history admission proof
        # changes. Deploy/preflight/owner/barrier sources remain byte-identical.
        SOURCE_CHANGES={'packages/application/business_data_formula_resume.py': {
            'previous': '9b53bb74f3cea64e52253354ee65650ff4059cee2b7226c9d42c5cf2011f4543',
            'merge': 'c797e47c8eeb88f3c249d192a6aac90ade833d7429317b34c587c5413b92ce26'}}),
}


def _profile(release_run_id):
    require(release_run_id in PRESYNC_PROFILES, 'release-not-reviewed')
    return PRESYNC_PROFILES[release_run_id]


def prove_failure(raw, gate, job, *, release_run_id=RUN):
    case = _profile(release_run_id)
    text = raw.decode('utf-8', errors='replace')
    required = (f'line {case.get("ADAPTER_LINE", 1208)}, in deploy_current_checkout',
        'run_stage("root-storage-preflight", root_storage_commands["preflight"],',
        'allow_transport_reconciliation=False)',
        '"stage": "root-storage-preflight", "ok": false',
        '"available_bytes": ' + str(case['AVAILABLE']), '"required_reserve_bytes": ' + str(case['RESERVE']),
        '"code": "storage_reserve_breach"', '"role": "' + case['ROLE'] + '"',
        '"phase": "prepared"', case['OWNER'], case['BASELINE'], case['PROFILE']['operation_id'])
    failures = re.findall(r'(?:subprocess\.)?CalledProcessError:.*?returned non-zero exit status (\d+)', text, re.DOTALL)
    require(gate == case['PROFILE']['gate_run_id'] and all(s in text for s in required)
        and r._storage_tail_gate_argument_matches(text, gate,
            runner_path='ci/github_release_runner.py', allow_expanded=False)
        and failures == ['3'] and 'exit status 255' not in text
        and 'status_artifact_readback"]' not in text
        and '"phase": "mutation_started"' not in text, 'failure-not-exact')
    return dict(job_name=job, job_log_sha256=r.digest(raw),
        stage='root-storage-preflight-before-owner-start', exit_status=3)


def evidence(client, *, release_run_id=RUN):
    case = _profile(release_run_id)
    result = r.collect_evidence(client, case['RUN'])
    require(all(result['original_receipt'].get(k) == v for k, v in case['PROFILE'].items()), 'source')
    require(result['gate_plan']['plan_sha256'] == case['PLAN'], 'plan')
    return result


def source_proof(*, release_run_id=RUN):
    case = _profile(release_run_id)
    # The canonical deploy/preflight is unchanged. Any helper transition must
    # be explicitly closed over both immutable old/new blobs in this profile.
    changes = case.get('SOURCE_CHANGES', {})
    changed = r._git(['diff', '--name-only', case['PREVIOUS'], case['PROFILE']['merge_sha'], '--', *CODE_PATHS]).stdout.splitlines()
    require(sorted(changed) == sorted(changes), 'guard-source-drift')
    for path, hashes in changes.items():
        require(path in CODE_PATHS and path not in r.RUNTIME_GUARD_PATHS, 'guard-transition-path')
        for name, revision in [('previous', case['PREVIOUS']), ('merge', case['PROFILE']['merge_sha'])]:
            blob = subprocess.run(['git', 'show', revision + ':' + path], cwd=r.ROOT,
                                  capture_output=True, check=True).stdout
            require(r.digest(blob) == hashes[name], 'guard-transition-blob')
    adapter = r._git(['show', case['PROFILE']['merge_sha'] + ':' + CODE_PATHS[0]]).stdout
    anchors = ['run_stage("auth-preflight", auth_env_preflight_command)',
        'run_stage("root-storage-preflight", root_storage_commands["preflight"],',
        "for owner_action in ('claim', 'start'):", 'run_stage("mkdir", mkdir_command)',
        'run_stage("sync", rsync_plan)']
    positions = [adapter.index(s) for s in anchors]
    require(positions == sorted(positions) and all(adapter.count(s) == 1 for s in anchors), 'stage-order')
    return {p: r.digest(subprocess.run(['git', 'show', case['PREVIOUS'] + ':' + p], cwd=r.ROOT,
        capture_output=True, check=True).stdout) for p in CODE_PATHS}


def owner_script(expected):
    return 'import json, hashlib, sys\nfrom pathlib import Path\n' + 'e = ' + repr(expected) + '\n' + textwrap.dedent('''
        sys.path.insert(0, e['app_dir'])
        from packages.application import business_data_deploy_protection as deploy
        from packages.application import business_data_maintenance_pause as pause
        from packages.application import business_data_held_formula as formula
        runtime = Path(e['runtime_dir'])
        owner = deploy.load(runtime)
        if not owner or owner['operation_id'] != e['operation']: raise SystemExit(40)
        if owner['phase'] not in e['phases'] or owner['expected_sha'] != e['expected_sha']: raise SystemExit(40)
        state = deploy._binding(runtime, owner)
        if state['window_id'] != e['window'] or state['baseline_fingerprint'] != e['baseline']: raise SystemExit(40)
        if e['owner_fingerprint'] and owner['fingerprint'] != e['owner_fingerprint']: raise SystemExit(40)
        systemd, reader, activity = deploy._clients(runtime, Path(e['env_file']), include_activity_reader=True)
        current = reader()
        if not current['quiet'] or not current['admission']['idle']: raise SystemExit(40)
        # During the native final finish, the complete markers and same active
        # owner authorize only finish. The formula proof requires a completed
        # owner and is mandatory in the subsequent terminal readback.
        if owner['phase'] != 'mutation_started':
            formula.unchanged(runtime, state, current, app_dir=Path(e['app_dir']),
                systemd=systemd, activity_reader=activity)
        for name, digest in e['code_hashes'].items():
            if hashlib.sha256((Path(e['app_dir']) / name).read_bytes()).hexdigest() != digest: raise SystemExit(40)
        print(json.dumps({'owner': owner, 'window': state['window_id'],
            'baseline': state['baseline_fingerprint'], 'quiet': True, 'code_hashes': e['code_hashes']}, sort_keys=True))
        ''')


def collect_owner(target, hashes, *, complete=False, finishing=False, release_run_id=RUN):
    case = _profile(release_run_id)
    if complete or finishing:
        hashes = {**hashes, **{path: transition['merge']
                              for path, transition in case.get('SOURCE_CHANGES', {}).items()}}
    expected = dict(app_dir=target.target_dir,
        runtime_dir=target.runtime_env['REGISTRY_UPLOAD_RUNTIME_DIR'], env_file=target.environment_file,
        operation=case['PROFILE']['operation_id'], expected_sha=case['PROFILE']['merge_sha'] if complete or finishing else '',
        phases=['mutation_started', 'complete'] if finishing else ['complete' if complete else 'prepared'],
        window=case['WINDOW'], baseline=case['BASELINE'],
        owner_fingerprint='' if complete or finishing else case['OWNER'], code_hashes=hashes)
    return r._run_remote_json(target, owner_script(expected))


def storage_preflight(target):
    from apps import registry_upload_http_entrypoint_hosted_runtime as hosted
    command = hosted._build_root_storage_policy_commands(target)['preflight']
    require(bool(command), 'missing-storage-guard')
    r._must_succeed('root-storage-preflight', command)
    return {'stage': 'root-storage-preflight', 'ok': True}


def fingerprint(value):
    return r.digest(r.canonical_bytes({k: v for k, v in value.items() if k != 'preview_fingerprint'}))


def build_preview(client, target, *, release_run_id=RUN):
    case = _profile(release_run_id)
    proof = evidence(client, release_run_id=release_run_id)
    original = proof['original_receipt']
    hashes = source_proof(release_run_id=release_run_id)
    require(target.target_id == 'wb_core_eu_hosted_runtime_active', 'target')
    result = dict(schema=r.RECOVERY_SCHEMA, state='reviewable', mode='preview', release_run_id=case['RUN'],
        recovery_case=case['CASE'], operation_id=r.recovery_operation_id(case['RUN'], original),
        source=original, failure=proof['failure'], runner=r.prove_repo_only_descendant(client, original),
        prestate=r.collect_prestate(target, case['PREVIOUS'], require_incomplete=False),
        prepared_owner=collect_owner(target, hashes, release_run_id=release_run_id), storage=storage_preflight(target),
        stages=['canonical-exact-merge-deploy-once', 'canonical-runtime-readback',
            'held-owner-finish', 'complete-runtime-finance-and-owner-readback'], forbidden_stages=['merge', 'deploy-replay'])
    result['preview_fingerprint'] = fingerprint(result)
    return result


def canonical_deploy(*, release_run_id=RUN):
    case = _profile(release_run_id)
    # Keep the trusted repo-only runner checked out. The deploy adapter computes
    # its identity from HEAD, so give it a separate clean exact-merge clone.
    # A linked worktree has a .git FILE, which the original adapter's '.git/'
    # directory-only rsync exclusion would copy into production. A local shared
    # clone keeps the original adapter untouched and excludes its .git directory.
    with tempfile.TemporaryDirectory(prefix='wb-core-pr1623-exact-') as directory:
        checkout = Path(directory) / 'source'
        r._git(['clone', '--shared', '--no-checkout', str(r.ROOT), str(checkout)])
        r._git(['-C', str(checkout), 'checkout', '--detach', case['PROFILE']['merge_sha']])
        require((checkout / '.git').is_dir(), 'checkout-git-must-be-directory')
        require(r._git(['-C', str(checkout), 'rev-parse', 'HEAD']).stdout.strip() == case['PROFILE']['merge_sha'], 'checkout-sha')
        env = os.environ.copy()
        env.update(WB_CORE_RELEASE_PR=str(case['PROFILE']['pull_request']),
            WB_CORE_RELEASE_HEAD=case['PROFILE']['head_sha'],
            WB_CORE_RELEASE_OPERATION_ID=case['PROFILE']['operation_id'],
            WB_CORE_RELEASE_DEFER_DEPLOY_OWNER_FINISH='true',
            WB_CORE_HOSTED_RUNTIME_TARGET_FILE=str(checkout / TARGET_RELATIVE))
        subprocess.run([sys.executable, 'apps/registry_upload_http_entrypoint_hosted_runtime.py', 'deploy'],
            cwd=checkout, env=env, check=True)
        if release_run_id == 53211290872:
            # Match the original runner's bounded cold-start and complete readback
            # before the existing Finance proof and owner finish.
            from ci.runtime_readiness import wait_for_startup
            target = json.loads((checkout / TARGET_RELATIVE).read_bytes())
            wait_for_startup(target, case['PROFILE']['merge_sha'], case['PROFILE']['operation_id'])
            r.release.runtime_readback(target, case['PROFILE']['merge_sha'])


def run(client, target, command, expected_fingerprint, *, release_run_id=RUN):
    case = _profile(release_run_id)
    require(command in {'preview', 'apply'}, 'command')
    proof = evidence(client, release_run_id=release_run_id)
    original = proof['original_receipt']
    runner = r.prove_repo_only_descendant(client, original)
    operation = r.recovery_operation_id(case['RUN'], original)
    claims = r._matching_comments(client, case['PROFILE']['pull_request'], r._claim_marker(operation))
    receipts = r._matching_comments(client, case['PROFILE']['pull_request'], r._receipt_marker(operation))
    if claims or receipts:
        require(len(claims) == 1 and claims[0].get('source') == original
            and claims[0].get('operation_id') == operation and claims[0].get('state') == 'claimed', 'existing-claim')
        if command == 'apply':
            require(claims[0].get('preview_fingerprint') == expected_fingerprint, 'existing-fingerprint')
        if receipts:
            require(len(receipts) == 1 and receipts[0].get('state') == 'complete'
                and receipts[0].get('source') == original
                and receipts[0].get('preview_fingerprint') == claims[0]['preview_fingerprint'], 'existing-receipt')
        try:
            final = r.collect_prestate(target, case['PROFILE']['merge_sha'], require_incomplete=False)
            require(final['finance_pilot'] == claims[0].get('finance_acceptance'), 'finance-drift')
            hashes = source_proof(release_run_id=release_run_id)
            collect_owner(target, hashes, finishing=True, release_run_id=release_run_id)
        except Exception:
            return dict(schema=r.RECOVERY_SCHEMA, state='ambiguous', operation_id=operation,
                reason='existing-claim-readback-only', source=original)
        if command == 'preview':
            return dict(schema=r.RECOVERY_SCHEMA, state='reviewable', operation_id=operation,
                preview_fingerprint=claims[0]['preview_fingerprint'], source=original,
                stages=['readback-only-owner-finish-and-terminal-receipt'], final_readback=final)
        require(r.prove_repo_only_descendant(client, original) == runner, 'final-main-drift')
        r._finish_deploy_protection(target, original)
        owner = collect_owner(target, hashes, complete=True, release_run_id=release_run_id)
        require(r.prove_repo_only_descendant(client, original) == runner, 'final-main-drift')
        if receipts:
            return {**receipts[0], 'fresh_final_readback': final, 'fresh_owner_readback': owner, 'runner': runner}
        result = dict(schema=r.RECOVERY_SCHEMA, state='complete', operation_id=operation,
            source=original, preview_fingerprint=claims[0]['preview_fingerprint'], runner=runner,
            final_readback=final, final_owner=owner)
        r._publish_once(client, case['PROFILE']['pull_request'], r._receipt_marker(operation), result)
        return result
    preview = build_preview(client, target, release_run_id=release_run_id)
    if command == 'preview':
        return preview
    require(command == 'apply' and preview['preview_fingerprint'] == expected_fingerprint, 'fingerprint')
    claim = dict(schema=r.RECOVERY_SCHEMA, state='claimed', operation_id=operation,
        source=original, preview_fingerprint=expected_fingerprint,
        finance_acceptance=preview['prestate']['finance_pilot'])
    if release_run_id == 53211290872:
        r._publish_once(client, case['PROFILE']['pull_request'], r._claim_marker(operation), claim, require_new=True)
    else:
        r._publish_once(client, case['PROFILE']['pull_request'], r._claim_marker(operation), claim)
    try:
        # Recheck the entire stable preview after durable claim and immediately
        # before the only deploy. Capacity is rechecked by the canonical adapter.
        require(build_preview(client, target, release_run_id=release_run_id) == preview, 'pre-deploy-drift')
        canonical_deploy(release_run_id=release_run_id)
        require(r.prove_repo_only_descendant(client, original) == runner, 'final-main-drift')
        final = r.collect_prestate(target, case['PROFILE']['merge_sha'], require_incomplete=False)
        require(final['finance_pilot'] == preview['prestate']['finance_pilot'], 'finance-drift')
        r._finish_deploy_protection(target, original)
        owner = collect_owner(target, source_proof(release_run_id=release_run_id), complete=True, release_run_id=release_run_id)
        require(r.prove_repo_only_descendant(client, original) == runner, 'final-main-drift')
        result = dict(schema=r.RECOVERY_SCHEMA, state='complete', operation_id=operation,
            source=original, preview_fingerprint=expected_fingerprint, runner=runner,
            final_readback=final, final_owner=owner)
        r._publish_once(client, case['PROFILE']['pull_request'], r._receipt_marker(operation), result)
        return result
    except Exception as exc:
        return dict(schema=r.RECOVERY_SCHEMA, state='ambiguous', operation_id=operation,
            source=original, preview_fingerprint=expected_fingerprint,
            reason=getattr(exc, 'reason', type(exc).__name__), recovery='readback-only; never repeat canonical deploy')
