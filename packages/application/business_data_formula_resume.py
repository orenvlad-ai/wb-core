"""Exact timer restore after one canonical, completed deploy formula-pin delta.

No unit, formula, owner policy or baseline writes. Ordinary exact-prior resume
remains strict. This separate authority owns only the existing restore/barrier
locks, private proof and restoration of original timer enabled/active pairs.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import selectors
import subprocess
import time
from datetime import datetime, timezone

from packages.application import business_data_maintenance_pause as pause
from packages.application import business_data_deploy_protection as deploy
from packages.application import business_data_write_barrier as barrier
from packages.application import business_data_schedule_profile as schedule

UNIT = 'wb-core-web-vitrina-finished-snapshot.service'
FORMULA_TARGET = 'canonical_formula_epoch'
COMPLAINTS_TARGET = 'complaints_http_dependency_removal'
COMPLAINTS_UNIT = 'wb-core-feedbacks-auto-complaints-tick.service'
COMPLAINTS_TIMER = 'wb-core-feedbacks-auto-complaints-tick.timer'
COMPLAINTS_TIMER_SHA256 = 'fee60b153b3dfc9c18a63eb23c79dfe0c11f6bb39b57fab636ae05c025c43444'
# Reviewed bytes of the old and new fragment. Only After= and Wants= lose
# wb-core-registry-http.service. No caller-provided hash or replacement text.
COMPLAINTS_BEFORE = '070afed7b5d926c3b528e93378928c71f8a0540bbe26c458f1054de80e8d2dea'
COMPLAINTS_AFTER = '30c70017109d90da5ea2b0f60237b07a86c94fbd7e89fda0730bcdae79404fca'
SYSTEMD_DIRECTORY = 'artifacts/registry_upload_http_entrypoint/systemd'
UNIT_RELATIVE = SYSTEMD_DIRECTORY + '/' + UNIT
# Older pauses predate collection of After/Wants. These are the actual implicit
# and explicit After dependencies on our canonical systemd host layout.
COMPLAINTS_AFTER_UNITS = {'-.mount', 'basic.target', 'network.target', 'sysinit.target',
                          'system.slice', 'systemd-journald.socket'}
CONTRACT_RELATIVE = 'artifacts/registry_upload_http_entrypoint/input/web_vitrina_history_runtime.json'
TARGET_RELATIVE = 'artifacts/registry_upload_http_entrypoint/input/hosted_runtime_target__europe_api.json'
DIRECTORY = '.business-data-formula-resume'
PLAN_SCHEMA = 'business_data_formula_resume_plan_v1'
STATE_SCHEMA = 'business_data_formula_resume_transition_v1'
RECEIPT_SCHEMA = 'business_data_formula_resume_receipt_v1'
PHASES = {'prepared', 'restoring', 'committed', 'released'}
EPOCH = r'wbc0069k16-reviewed-native-v1:[0-9a-f]{64}'
PIN = re.compile(r'--formula-epoch (' + EPOCH + r')(?=\s|;|$)')
CONFIG_PROPERTIES = ('FragmentPath', 'DropInPaths', 'ExecStart', 'Triggers', 'Persistent',
    'TimersCalendar', 'TimersMonotonic', 'AccuracyUSec', 'RandomizedDelayUSec', 'RemainAfterElapse')

BUYER_UNIT = 'wb-core-buyer-authenticated-collect.service'
# Reviewed installed base 678f6130fc6d3f86ee9a29562f29dc5284f468e3.
# The reviewed FBO activation extension changes only an explicit default-False
# lease branch. guarded_cli/admitted_write and both ordinary barrier checks are
# unchanged; neither default CLI may request the typed FBO activation owner.
# Formula pins alone do not prove that this CLI is guarded before main().
BUYER_GUARD_SOURCES = {
    # Both entrypoints acquire default procedure admission before main and hold
    # heavy admission through the browser and the final observation writes.
    'apps/wb_buyer_authenticated_collect.py': (
        '4e83abf431b9c975ecf44fa26fc16b7ec678710fcfb8f7c675c3ccdd10ca6505',
        '7afd557b44e0b9c7723efa15af472ecb0f2e74cf0b9965fdd3f9dc3246afba4d',
        # Cycle owner refuses standalone work after the same default admission.
        '27c48a9edfe35fcda3b0c7dd222c9aea14b1c381dd1764ac5cd4861fc7047eed',
    ),
    'packages/application/business_data_procedure_admission.py': '2ba3dd96c2879bbece12e3133edffb4758bcb305d24663fbe133255a91d02096',
    'packages/application/business_data_write_barrier.py': (
        'f39e27d2c9f54812a565bc670fd79ea5132552caf8c82d9bc4360d2d408bb116',
        # Same admission checks; release receipt now names its reviewed target.
        '0d1781c610a375b93c946d5f5c639c8b65619af378e1548dc20015cb7b346f47',
    ),
}


# The guarded entrypoints and write barrier are identical in both installations.
# In the journaled build the shared decorator emits only after default admission.
# The optional held web-source owner is never selected by these timer commands.
ADMISSION_SOURCE = 'packages/application/business_data_procedure_admission.py'
JOURNALED_GUARD_SOURCES = {
    # Preserve the previous journaled installation and this exact reviewed
    # optional rating-history lease. Default timer guards are unchanged.
    ADMISSION_SOURCE: (
        '72d59fa7f9700b7103f76ccac1deb5a5ca46be2e64f6dde52e9afe14c77332f6',
        '2c30ae8ed018cf5f719bc9e14c43b097d66f2fb085d67f64a62c489b8190d864',
    ),
    # Both reviewed serializers emit only bounded procedure diagnostics.
    # The latter adds the source-watch event classes.
    'packages/procedure_journal.py': (
        '17fbdfaf1487aee63d7d883a4bcea07b97cbbbb6fc9308cd2d1d8d80e8334ace',
        '5ecd7ccec540f39d1f128d3e1d6a1faaad316f63012b76bf0d2d231829e5f20c',
    ),
    'packages/procedure_journal_writer.py': '572f664b491ea1f5f067c434a2e6622fef17eefb5fc4fba9fbccec4c9d5a64bd',
}


# Exact additional default-guarded CLIs in reviewed installed bases.
# No arbitrary failed service or disabled original timer can use this proof.
OBSERVER_UNIT = 'wb-core-change-registry-observer.service'
GUARDED_SERVICE_SPECS = {
    # Installed 7fd8f49b. The scheduled entrypoint uses a relative script.
    # Its default guard runs before parsing, environment loading or scan().
    OBSERVER_UNIT: (
        'apps/change_registry_observer.py',
        '728956ca95bb6a54bbf1e60929a9afe31cb86b8c672f74d11488c618ade5f5e3',
        'WB Core read-only Prices and Ads Change Registry observer',
        '--runtime-dir {runtime} --env-file /opt/wb-ai/.env scan --trigger scheduled --requested-by systemd'),
    'wb-core-feedbacks-auto-complaints-tick.service': (
        'apps/sheet_vitrina_v1_feedbacks_auto_complaints_tick.py',
        ('72fe10ab5b945544876af534ee9fa4e1b7caca64ea364e8f6b15cb87905d2430',
         # The narrow complaints service still enters guard_cli before main.
         'a7e7a9980151518e8ab03fe3925a81051dc996470bd318bedcd1d898e65a3e83'),
        'WB Core Feedbacks Auto Complaints Due Tick', '--runtime-dir {runtime}'),
    'wb-core-sheet-vitrina-health-candidate.service': (
        'apps/sheet_vitrina_v1_health_tick.py',
        '87548fc0e7427179cfd5d1eb35c39bd099c23b15f5107558e3f9a8f730ac8606',
        'WB Core Web Vitrina 06:30 Health Candidate', '--phase candidate --timeout-seconds 1500'),
    'wb-core-sheet-vitrina-health-confirmation.service': (
        'apps/sheet_vitrina_v1_health_tick.py',
        '87548fc0e7427179cfd5d1eb35c39bd099c23b15f5107558e3f9a8f730ac8606',
        'WB Core Web Vitrina 07:30 Health Confirmation', '--phase confirmation --timeout-seconds 1500'),
}


def _validate_duration(value):
    if value == '0':
        return
    # systemd usec_t is uint64; UINT64_MAX is the unsupported infinity sentinel.
    # Native constants: systemd/v255/src/basic/time-util.h (month = 2629800s).
    units = {'month': 2629800000000, 'w': 604800000000, 'd': 86400000000,
             'h': 3600000000, 'min': 60000000, 's': 1000000, 'ms': 1000, 'us': 1}
    if len(value) > 256:
        raise RuntimeError('formula resume invalid loaded duration')
    total, previous = 0, -1
    for token in value.split(' '):
        match = re.fullmatch(r'(0|[1-9][0-9]{0,19})(?:\.([0-9]{1,6}))?(month|w|d|h|min|s|ms|us)', token)
        if match is None:
            raise RuntimeError('formula resume invalid loaded duration')
        whole, fraction, unit = match.groups()
        rank = tuple(units).index(unit)
        if rank <= previous:
            raise RuntimeError('formula resume invalid loaded duration')
        previous = rank
        usecs = int(whole) * units[unit]
        if fraction:
            numerator, denominator = int(fraction) * units[unit], 10 ** len(fraction)
            if numerator % denominator:
                raise RuntimeError('formula resume invalid loaded duration')
            usecs += numerator // denominator
        if usecs == 0 or total + usecs >= (1 << 64) - 1:
            raise RuntimeError('formula resume invalid loaded duration')
        total += usecs


def _validate_calendar(value):
    # Only the normalized operand families present in our native readback.
    # Validation never rewrites/sorts the retained static schedule text.
    parts = value.split(' ')
    if len(parts) not in {2, 3} or (len(parts) == 3 and parts[2] not in {
            'UTC', 'Europe/Moscow', 'Asia/Yekaterinburg', 'Asia/Tbilisi'}):
        raise RuntimeError('formula resume unsupported loaded calendar')
    if parts[0] != '*-*-*':
        try:
            if re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', parts[0]) is None or datetime.strptime(parts[0], '%Y-%m-%d').strftime('%Y-%m-%d') != parts[0]:
                raise ValueError('invalid date')
        except ValueError:
            raise RuntimeError('formula resume invalid loaded calendar date') from None
    fields = parts[1].split(':')
    if len(fields) != 3:
        raise RuntimeError('formula resume unsupported loaded calendar')
    for index, (field, maximum) in enumerate(zip(fields, (23, 59, 59))):
        if field == '*':
            continue
        if '/' in field:
            match = re.fullmatch(r'([0-9]{2})/([1-9][0-9]?)', field)
            if index != 0 or match is None or int(match[1]) > maximum or int(match[2]) > maximum:
                raise RuntimeError('formula resume invalid loaded calendar range')
        else:
            if re.fullmatch(r'[0-9]{2}(?:,[0-9]{2})*', field) is None:
                raise RuntimeError('formula resume invalid loaded calendar range')
            values = [int(v) for v in field.split(',')]
            if any(v > maximum for v in values) or values != sorted(set(values)):
                raise RuntimeError('formula resume invalid loaded calendar range')


def _loaded_records(value, property_name, *, running_baseline=None):
    """Parse the complete native serialization, retaining every static operand.

    Only documented runtime tails are separated. Unknown shapes do not fall
    back to raw equality, even when two malformed observations are identical.
    """
    if not isinstance(value, str) or len(value) > 65536 or re.search(r'[\x00-\x1f\x7f]', value):
        raise RuntimeError('formula resume malformed loaded property: ' + property_name)
    if value == '':
        return ()
    duration = r'(?:0|(?:[0-9]+(?:\.[0-9]+)?(?:month|w|d|h|min|s|ms|us)(?: [0-9]+(?:\.[0-9]+)?(?:month|w|d|h|min|s|ms|us))*))'
    timestamp = r'(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) [0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2} UTC'
    if property_name == 'ExecStart':
        pattern = (r'\{ path=(?P<path>[^;{}]+) ; argv\[\]=(?P<argv>[^;{}]+) ; ignore_errors=(?P<ignore>yes|no)'
            r' ; start_time=\[(?P<start>n/a|' + timestamp + r')\] ; stop_time=\[(?P<stop>n/a|' + timestamp + r')\]'
            r' ; pid=(?P<pid>0|[1-9][0-9]*) ; code=(?P<code>\(null\)|exited|killed|dumped)'
            r' ; status=(?P<status>[0-9]+(?:/[0-9]+)?) \}')
    elif property_name == 'TimersCalendar':
        pattern = r'\{ OnCalendar=(?P<operand>[^;{}]+) ; next_elapse=(?P<next>\(null\)|' + timestamp + r') \}'
    elif property_name == 'TimersMonotonic':
        pattern = r'\{ (?P<trigger>OnActiveUSec|OnBootUSec|OnStartupUSec|OnUnitActiveUSec|OnUnitInactiveUSec)=(?P<operand>' + duration + r') ; next_elapse=(?P<next>' + duration + r') \}'
    else:
        raise RuntimeError('formula resume unknown loaded property')
    result, offset = [], 0
    while offset < len(value):
        match = re.compile(pattern).match(value, offset)
        if match is None:
            raise RuntimeError('formula resume malformed loaded property: ' + property_name)
        fields = match.groupdict()
        for field in ('start', 'stop', 'next'):
            observed = fields.get(field, '')
            if re.fullmatch(timestamp, observed):
                try:
                    parsed = datetime.strptime(observed, '%a %Y-%m-%d %H:%M:%S UTC')
                    if parsed.strftime('%a %Y-%m-%d %H:%M:%S UTC') != observed:
                        raise ValueError('weekday mismatch')
                except ValueError:
                    raise RuntimeError('formula resume invalid loaded timestamp') from None
        if property_name == 'ExecStart':
            if not fields['path'].startswith('/') or fields['path'].strip() != fields['path'] or fields['argv'].strip() != fields['argv']:
                raise RuntimeError('formula resume invalid loaded command')
            if len(fields['pid']) > 10 or int(fields['pid']) > 2147483647 or any(
                    len(v) > 3 or int(v) > 255 for v in fields['status'].split('/')):
                raise RuntimeError('formula resume invalid loaded execution number')
            if fields['code'] == '(null)':
                reset = (fields['pid'], fields['start'], fields['stop'], fields['status']) == ('0', 'n/a', 'n/a', '0/0')
                # Only an immutable pre-pause activating/start observation may
                # retain this tail. Current/held/committed comparisons never
                # supply this context, even if their other fields claim idle.
                observed = (running_baseline or {}).get('properties') or {}
                running = (fields['pid'] != '0' and fields['start'] != 'n/a'
                    and fields['stop'] == 'n/a' and fields['status'] == '0/0'
                    and (running_baseline or {}).get('is_active') == 'activating'
                    and all(observed.get(key) == expected for key, expected in {
                        'LoadState': 'loaded', 'ActiveState': 'activating', 'SubState': 'start',
                        'MainPID': fields['pid'], 'ExecMainStartTimestamp': fields['start'],
                        'ExecMainCode': '0', 'ExecMainStatus': '0'}.items()))
                if not (reset or running):
                    raise RuntimeError('formula resume unproven loaded execution state')
            elif (fields['pid'] == '0' or 'n/a' in (fields['start'], fields['stop'])
                    or datetime.strptime(fields['stop'], '%a %Y-%m-%d %H:%M:%S UTC') < datetime.strptime(fields['start'], '%a %Y-%m-%d %H:%M:%S UTC')):
                raise RuntimeError('formula resume unproven loaded execution state')
            static = (fields['path'], fields['argv'], fields['ignore'])
        elif property_name == 'TimersCalendar':
            # Native systemctl expands these captured calendars to date/time
            # operands; retain their exact timezone and all schedule tokens.
            _validate_calendar(fields['operand'])
            static = ('OnCalendar', fields['operand'])
        else:
            _validate_duration(fields['operand'])
            _validate_duration(fields['next'])
            static = (fields['trigger'], fields['operand'])
        if static in result:
            raise RuntimeError('formula resume duplicate loaded record')
        result.append(static)
        offset = match.end()
        if offset < len(value):
            if value[offset:offset + 2] != ' {':
                raise RuntimeError('formula resume extra loaded tokens')
            offset += 1
    return tuple(result)


def _loaded_configuration(properties, *, running_baseline=None):
    result = {}
    for key in CONFIG_PROPERTIES:
        present = key in properties
        value = properties.get(key)
        if present and key in {'ExecStart', 'TimersCalendar', 'TimersMonotonic'}:
            value = _loaded_records(value, key, running_baseline=running_baseline)
        result[key] = (present, value)  # Missing and empty are different evidence.
    return result


def _same_unit_configuration(original, actual, *, original_is_baseline=False):
    left, right = original.get('properties') or {}, actual.get('properties') or {}
    digest = left.get('UnitContentDigest')
    if not isinstance(digest, str) or re.fullmatch(r'sha256:[0-9a-f]{64}', digest) is None:
        raise RuntimeError('formula resume loaded content digest absent/invalid')
    for properties in (left, right):
        if (not isinstance(properties.get('FragmentPath'), str) or not properties['FragmentPath'].startswith('/')
                or not isinstance(properties.get('DropInPaths'), str)):
            raise RuntimeError('formula resume loaded fragment/dropin evidence absent')
    return (digest == right.get('UnitContentDigest')
        and _loaded_configuration(left, running_baseline=original if original_is_baseline else None)
        == _loaded_configuration(right))


def _bytes(path: Path, bound: int = 1024 * 1024) -> bytes:
    if not path.is_absolute() or any(p.is_symlink() for p in (path, *path.parents)):
        raise RuntimeError('formula resume evidence path is not exact/non-symlink')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > bound:
            raise RuntimeError('formula resume evidence exceeds regular-file bound')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            data = stream.read(bound + 1)
        if len(data) > bound:
            raise RuntimeError('formula resume evidence exceeds read bound')
        return data
    finally:
        os.close(fd)


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _path(runtime, operation_id):
    if barrier._validate_identifier(operation_id, label='formula resume operation') != operation_id:
        raise RuntimeError('formula resume operation must be exact')
    root = runtime / DIRECTORY
    if any(p.is_symlink() for p in (root, *root.parents)) or (root.exists() and (
            not root.is_dir() or root.stat().st_mode & 0o077)):
        raise RuntimeError('formula resume directory is unsafe')
    return root / (operation_id + '.json')


def load(runtime, operation_id):
    value = schedule.read_private(_path(Path(runtime).resolve(), operation_id), optional=True)
    if value is None:
        return None
    if (value.get('schema_version') != STATE_SCHEMA or value.get('phase') not in PHASES
            or value.get('fingerprint') != pause.fingerprint({k: v for k, v in value.items() if k != 'fingerprint'})):
        raise RuntimeError('formula resume transition is invalid')
    plan = value.get('plan') or {}
    if (plan.get('schema_version') != PLAN_SCHEMA or plan.get('operation_id') != operation_id
            or plan.get('runtime_dir') != str(Path(runtime).resolve())
            or plan.get('fingerprint') != pause.fingerprint({k: v for k, v in plan.items() if k != 'fingerprint'})
            or plan.get('baseline_fingerprint') != pause.fingerprint(plan.get('baseline'))):
        raise RuntimeError('formula resume immutable plan is invalid')
    if value['phase'] == 'released':
        prove_recorded_release(value, value.get('release_proof'))
    return value


def assert_no_partial_transition(runtime, *, recovering_operation=''):
    runtime = Path(runtime).resolve()
    root = _path(runtime, 'inventory-probe').parent
    if not root.exists():
        return
    for index, path in enumerate(root.iterdir()):
        if index >= 128 or path.suffix != '.json':
            raise RuntimeError('formula resume transition inventory is unsafe/excessive')
        if load(runtime, path.stem)['phase'] != 'released' and path.stem != recovering_operation:
            raise RuntimeError('formula resume requires exact same-operation recovery')


def _save(runtime, state, event):
    path = _path(runtime, state['plan']['operation_id'])
    # Refuse foreign state or symlink replacement even for a terminal checkpoint.
    previous = load(runtime, state['plan']['operation_id'])
    if previous and (previous['plan'] != state['plan'] or previous['actor'] != state['actor']):
        raise RuntimeError('formula resume frozen identity differs')
    state['updated_at'] = pause.now_iso()
    state['fingerprint'] = pause.fingerprint({k: v for k, v in state.items() if k != 'fingerprint'})
    if len(barrier._canonical_json(state).encode()) > 2 * 1024 * 1024:
        raise RuntimeError('formula resume durable proof exceeds bound')
    audit = runtime / '.business-data-formula-resume-audit.jsonl'
    if audit.is_symlink() or (audit.exists() and (not audit.is_file() or audit.stat().st_mode & 0o077)):
        raise RuntimeError('formula resume audit is unsafe')
    if not path.parent.exists():
        path.parent.mkdir(mode=0o700)
    barrier._atomic_write_private_json(path, state)
    barrier._append_private_audit(audit, dict(event=event, operation_id=state['plan']['operation_id'],
        phase=state['phase'], captured_at=state['updated_at'], plan_fingerprint=state['plan']['fingerprint'],
        proof=state['plan'] if event == 'prepared' else state.get('receipt') if event == 'committed' else None))


def _authority(runtime, operation_id, window_id, expected_sha, app, unit_directory, systemd, *, _completed_owner=None):
    deploy._sha(expected_sha)
    from packages.application import business_data_held_formula as held_formula
    owner = (held_formula.completed_owner(runtime, deploy.load(runtime), app, unit_directory)
             if _completed_owner is None else _completed_owner)
    if (not owner or owner['phase'] != 'complete' or owner['operation_id'] != operation_id
            or owner['window_id'] != window_id or owner['expected_sha'] != expected_sha):
        raise RuntimeError('formula resume requires same completed canonical deploy owner')
    marker = _bytes(app / '.wb-core-runtime-sha', 256)
    metadata_bytes = _bytes(app / '.wb-core-deploy.json', 16384)
    metadata = json.loads(metadata_bytes)
    if (marker.decode().strip() != expected_sha or metadata.get('schema_version') != 'wb_core_deploy_metadata_v2'
            or metadata.get('commit') != expected_sha or metadata.get('deployment_complete') is not True):
        raise RuntimeError('formula resume completed runtime markers differ')
    target_bytes = _bytes(app / TARGET_RELATIVE)
    target = json.loads(target_bytes)
    if (target.get('target_status') != 'active' or target.get('target_id') != 'wb_core_eu_hosted_runtime_active'
            or target.get('target_dir') != str(app) or target.get('systemd_unit_directory') != str(unit_directory)
            or (target.get('runtime_env') or {}).get('REGISTRY_UPLOAD_RUNTIME_DIR') != str(runtime)
            or target.get('systemd_units_source_dir') != 'artifacts/registry_upload_http_entrypoint/systemd'
            or not any(v.get('name') == UNIT for v in target.get('managed_systemd_units', []))):
        raise RuntimeError('formula resume canonical europe managed target differs')
    registry = systemd.unit_state('wb-core-registry-http.service')
    if (registry.get('is_active') != 'active' or (registry.get('properties') or {}).get('LoadState') != 'loaded'
            or int((registry.get('properties') or {}).get('MainPID') or 0) <= 0):
        raise RuntimeError('formula resume live registry proof is absent')
    contract_bytes = _bytes(app / CONTRACT_RELATIVE)
    contract = json.loads(contract_bytes)
    hashes = contract.get('formula_code_hashes')
    if not isinstance(hashes, dict) or not 1 <= len(hashes) <= 128:
        raise RuntimeError('formula resume formula hash set is invalid')
    total = 0
    for relative, expected in hashes.items():
        path = Path(relative)
        if (path.is_absolute() or '..' in path.parts or not path.parts or path.parts[0] != 'packages'
                or re.fullmatch('[0-9a-f]{64}', str(expected)) is None):
            raise RuntimeError('formula resume formula path/hash is invalid')
        data = _bytes(app / path, 16 * 1024 * 1024)
        total += len(data)
        if total > 64 * 1024 * 1024 or _hash(data) != expected:
            raise RuntimeError('formula resume actual formula source hash differs/bound exceeded')
    # This is the native history formula-epoch algorithm, with no mount/write work.
    epoch = 'wbc0069k16-reviewed-native-v1:' + _hash(json.dumps(hashes, sort_keys=True, separators=(',', ':')).encode())
    if contract.get('formula_epoch') != epoch:
        raise RuntimeError('formula resume current formula epoch differs')
    return dict(owner=owner, marker_sha256=_hash(marker), metadata_sha256=_hash(metadata_bytes),
        target_sha256=_hash(target_bytes), contract_sha256=_hash(contract_bytes), formula_code_hashes=hashes,
        new_epoch=epoch, registry_main_pid=int(registry['properties']['MainPID']))


def _delta(baseline, current, app, unit_directory, epoch):
    original = baseline['units'][UNIT]['properties']
    actual = current['units'][UNIT]['properties']
    fragment = unit_directory / UNIT
    if (original.get('FragmentPath') != str(fragment) or actual.get('FragmentPath') != str(fragment)
            or original.get('DropInPaths', '') != actual.get('DropInPaths', '')
            or not original.get('UnitContentDigest')):
        raise RuntimeError('formula resume baseline fragment/dropin/digest binding differs')
    old_matches = PIN.findall(original.get('ExecStart', ''))
    new_matches = PIN.findall(actual.get('ExecStart', ''))
    if len(old_matches) != 1 or new_matches != [epoch] or old_matches[0] == epoch:
        raise RuntimeError('formula resume requires exactly one changed loaded epoch')
    old = old_matches[0]
    try:
        _loaded_records(original['ExecStart'], 'ExecStart', running_baseline=baseline['units'][UNIT])
        _loaded_records(actual['ExecStart'], 'ExecStart')
    except RuntimeError as exc:
        raise RuntimeError('formula resume loaded ExecStart has another delta') from exc
    before_config = _loaded_configuration(original, running_baseline=baseline['units'][UNIT])
    after_config = _loaded_configuration(actual)
    restored = tuple((path, argv.replace(epoch, old, 1), ignore)
                     for path, argv, ignore in after_config['ExecStart'][1])
    if restored != before_config['ExecStart'][1]:
        raise RuntimeError('formula resume loaded ExecStart has another delta')
    for key in CONFIG_PROPERTIES:
        if key != 'ExecStart' and after_config[key] != before_config[key]:
            raise RuntimeError('formula resume non-epoch loaded property differs: ' + key)
    installed = _bytes(fragment)
    if installed != _bytes(app / UNIT_RELATIVE):
        raise RuntimeError('formula resume installed fragment is not canonical deploy artifact')
    literal = ('--formula-epoch ' + epoch).encode()
    if installed.count(literal) != 1 or PIN.findall(installed.decode()) != [epoch]:
        raise RuntimeError('formula resume canonical fragment pin is not singular')
    reconstructed = installed.replace(literal, ('--formula-epoch ' + old).encode(), 1)
    paths = [fragment, *map(Path, shlex.split(actual.get('DropInPaths', '')))]
    if len(set(paths)) != len(paths) or len(paths) > 32:
        raise RuntimeError('formula resume loaded content inventory is invalid')
    after = [dict(path=str(p), sha256=_hash(installed if p == fragment else _bytes(p))) for p in paths]
    before = [dict(v, sha256=_hash(reconstructed)) if v['path'] == str(fragment) else v for v in after]
    if (pause.fingerprint(before) != original['UnitContentDigest']
            or pause.fingerprint(after) != actual.get('UnitContentDigest')):
        raise RuntimeError('formula resume aggregate baseline reconstruction differs')
    return dict(unit=UNIT, old_epoch=old, new_epoch=epoch, old_fragment_sha256=_hash(reconstructed),
        installed_fragment_sha256=_hash(installed), before_contents=before, after_contents=after,
        old_unit_digest=pause.fingerprint(before), new_unit_digest=pause.fingerprint(after))


def _prove_complaints_timer(baseline, current, app, directory):
    fragment = directory / COMPLAINTS_TIMER
    installed = _bytes(fragment)
    if (_hash(installed) != COMPLAINTS_TIMER_SHA256
            or installed != _bytes(app / SYSTEMD_DIRECTORY / COMPLAINTS_TIMER)):
        raise RuntimeError('formula resume complaints timer fragment differs')
    digest = pause.fingerprint([dict(path=str(fragment), sha256=COMPLAINTS_TIMER_SHA256)])
    for snapshot in (baseline, current):
        props = snapshot['units'][COMPLAINTS_TIMER]['properties']
        if (props.get('LoadState') != 'loaded' or props.get('Triggers') != COMPLAINTS_UNIT
                or props.get('FragmentPath') != str(fragment) or props.get('DropInPaths') != ''
                or props.get('UnitContentDigest') != digest):
            raise RuntimeError('formula resume complaints timer trigger or loaded fragment differs')


def _target_delta(runtime, baseline, current, app, directory, authority, target, *, preceding_claim=None):
    epoch = authority['new_epoch']
    if target == FORMULA_TARGET:
        return _delta(baseline, current, app, directory, epoch)
    if target != COMPLAINTS_TARGET:
        raise RuntimeError('formula resume unknown target')
    original = baseline['units'][COMPLAINTS_UNIT]
    loaded = current['units'][COMPLAINTS_UNIT]['properties']
    prior = original['properties']
    fragment = directory / COMPLAINTS_UNIT
    packaged = app / SYSTEMD_DIRECTORY / COMPLAINTS_UNIT
    installed = _bytes(fragment)
    if (_hash(installed) != COMPLAINTS_AFTER or installed != _bytes(packaged)
            or any(v.get('FragmentPath') != str(fragment) or v.get('DropInPaths') != ''
                   for v in (prior, loaded))):
        raise RuntimeError('formula resume complaints canonical fragment/dropins differ')
    before = pause.fingerprint([dict(path=str(fragment), sha256=COMPLAINTS_BEFORE)])
    after = pause.fingerprint([dict(path=str(fragment), sha256=COMPLAINTS_AFTER)])
    if prior.get('UnitContentDigest') != before or loaded.get('UnitContentDigest') != after:
        raise RuntimeError('formula resume complaints before/after digest differs')
    command, = (line.removeprefix('ExecStart=') for line in installed.decode().splitlines()
                if line.startswith('ExecStart='))
    config = _loaded_configuration(loaded)
    if (config != _loaded_configuration(prior, running_baseline=original)
            or config['ExecStart'][1] != (('/usr/bin/python3', command, 'no'),)):
        raise RuntimeError('formula resume complaints loaded command/configuration differs')
    # Systemd adds ordering dependencies (e.g. journal, slice, mounts). Verify
    # the two reviewed directives took effect and bind all loaded dependencies
    # to the reviewed plan across every restore and retained-claim readback.
    after_units = sorted(loaded.get('After', '').split())
    wants = sorted(loaded.get('Wants', '').split())
    if (loaded.get('NeedDaemonReload') != 'no' or wants != ['network.target']
            or 'network.target' not in after_units or 'wb-core-registry-http.service' in after_units):
        raise RuntimeError('formula resume complaints loaded dependencies differ')
    # Loading the timer adds its implicit Before=service edge. Keep the
    # reviewed order and plan fingerprint; the receipt retains the raw After.
    if COMPLAINTS_TIMER in after_units and COMPLAINTS_TIMER not in prior.get('After', '').split():
        _prove_complaints_timer(baseline, current, app, directory)
        after_units.remove(COMPLAINTS_TIMER)
    if any(key in prior for key in ('After', 'Wants', 'NeedDaemonReload')):
        if prior.get('NeedDaemonReload') != 'no':
            raise RuntimeError('formula resume complaints prior loaded configuration unproven')
        for key, actual in (('After', after_units), ('Wants', wants)):
            if sorted(prior.get(key, '').split()) != sorted([*actual, 'wb-core-registry-http.service']):
                raise RuntimeError('formula resume complaints prior loaded dependencies differ')
    elif after_units != sorted(COMPLAINTS_AFTER_UNITS):
        raise RuntimeError('formula resume complaints historical loaded ordering differs')
    target_spec = json.loads(_bytes(app / TARGET_RELATIVE))
    managed = [v for v in target_spec['managed_systemd_units'] if v.get('name') == COMPLAINTS_UNIT]
    if managed != [dict(name=COMPLAINTS_UNIT, enable=False, restart=False)]:
        raise RuntimeError('formula resume complaints managed target differs')
    formula_delta = None
    previous = None
    if not _same_unit_configuration(baseline['units'][UNIT], current['units'][UNIT], original_is_baseline=True):
        formula_delta = _delta(baseline, current, app, directory, epoch)
        from packages.application import business_data_held_formula as held_formula
        # Before the next sync the retained claim already authenticates this
        # previous completed plan. Its predecessor file was replaced by that
        # same claim. CLI preview/apply always require the current file.
        previous = preceding_claim or held_formula.preceding_formula(runtime, authority, app, directory, formula_delta)
    else:
        formula_props = current['units'][UNIT]['properties']
        formula_fragment = _bytes(directory / UNIT)
        if (formula_props['FragmentPath'] != str(directory / UNIT) or formula_fragment != _bytes(app / UNIT_RELATIVE)
                or PIN.findall(formula_fragment.decode()) != [epoch] or PIN.findall(formula_props['ExecStart']) != [epoch]):
            raise RuntimeError('formula resume unchanged canonical formula pin differs')
    return dict(unit=COMPLAINTS_UNIT, old_fragment_sha256=COMPLAINTS_BEFORE, installed_fragment_sha256=COMPLAINTS_AFTER,
                old_unit_digest=before, new_unit_digest=after, loaded_after=after_units, loaded_wants=wants,
                formula_delta=formula_delta, preceding_formula_claim=previous)


def _buyer_native_read(command):
    """One native read, bounded in bytes and elapsed time; never retry."""
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    data = bytearray()
    deadline = time.monotonic() + 5
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise RuntimeError('formula resume buyer journal timeout')
                part = os.read(process.stdout.fileno(), 4096)
                if not part:
                    break
                data.extend(part)
                if len(data) > 65536:
                    raise RuntimeError('formula resume buyer journal exceeds bound')
        if process.wait(timeout=max(0.001, deadline - time.monotonic())) != 0:
            raise RuntimeError('formula resume buyer journal read failed')
        return bytes(data)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=1)
        process.stdout.close()


def _buyer_journal(boot_id, start, stop):
    return _service_journal(BUYER_UNIT, boot_id, start, stop)


def _service_journal(unit, boot_id, start, stop):
    return _buyer_native_read(['/usr/bin/journalctl', '--no-pager', '--output=json', '--all', '-n', '5',
        '--boot=' + boot_id, '--unit=' + unit,
        '--since=@' + str(start), '--until=@' + str(stop + 1),
        '--output-fields=MESSAGE,UNIT,_PID,_SYSTEMD_UNIT,_BOOT_ID,_SYSTEMD_INVOCATION_ID,__REALTIME_TIMESTAMP'])


def _buyer_invocation():
    return _service_invocation(BUYER_UNIT)


def _service_invocation(unit):
    result = _buyer_native_read(['/usr/bin/systemctl', 'show', unit, '--property=InvocationID', '--no-pager'])
    if not re.fullmatch(rb'InvocationID=[0-9a-f]{32}\n?', result):
        raise RuntimeError('formula resume buyer invocation is unproven')
    return result.decode().strip().split('=', 1)[1]


def _observer_directory(app):
    raw = _buyer_native_read(['/usr/bin/systemctl', 'show', OBSERVER_UNIT,
                              '--property=WorkingDirectory', '--no-pager'])
    expected = ('WorkingDirectory=' + str(app)).encode()
    if raw not in (expected, expected + b'\n'):
        raise RuntimeError('formula resume observer working directory differs')


def _buyer_reset_terminal():
    return _service_reset_terminal(BUYER_UNIT)


def _service_reset_terminal(unit):
    """Independent native terminal identity when the ExecStart tail is fully reset."""
    raw = _buyer_native_read(['/usr/bin/systemctl', 'show', unit,
        '--property=ExecMainPID,ExecMainStartTimestamp,ExecMainExitTimestamp,InvocationID', '--no-pager'])
    try:
        lines = raw.decode('ascii').splitlines()
        fields = dict(line.split('=', 1) for line in lines)
    except (UnicodeError, ValueError) as exc:
        raise RuntimeError('formula resume buyer reset terminal is malformed') from exc
    if (len(lines) != 4 or set(fields) != {'ExecMainPID', 'ExecMainStartTimestamp',
            'ExecMainExitTimestamp', 'InvocationID'}
            or re.fullmatch(r'[1-9][0-9]{0,9}', fields['ExecMainPID']) is None
            or int(fields['ExecMainPID']) > 2147483647
            or re.fullmatch(r'[0-9a-f]{32}', fields['InvocationID']) is None):
        raise RuntimeError('formula resume buyer reset terminal identity differs')
    for key in ('ExecMainStartTimestamp', 'ExecMainExitTimestamp'):
        value = fields[key]
        try:
            parsed = datetime.strptime(value, '%a %Y-%m-%d %H:%M:%S UTC')
            if parsed.strftime('%a %Y-%m-%d %H:%M:%S UTC') != value:
                raise ValueError('noncanonical timestamp')
        except ValueError as exc:
            raise RuntimeError('formula resume buyer reset terminal timestamp differs') from exc
    if fields['ExecMainExitTimestamp'][4:] < fields['ExecMainStartTimestamp'][4:]:
        raise RuntimeError('formula resume buyer reset terminal order differs')
    return fields


def _buyer_guarded_completion(runtime, plan, old, current, systemd, activity_reader, proc_root):
    return _guarded_service_completion(runtime, plan, old, current, systemd, activity_reader, proc_root,
                                       unit=BUYER_UNIT)


def _guarded_service_completion(runtime, plan, old, current, systemd, activity_reader, proc_root, *, unit):
    """Explicitly listed guarded timer completions; no generic failed-state exemption.

    Preview/prepared never use it. The original failed pair is not restored;
    the dated deviation is retained explicitly in the committed receipt.
    """
    if unit == BUYER_UNIT:
        sources = BUYER_GUARD_SOURCES
        description = 'WB Core account-scoped buyer price observations'
        argv = '/usr/bin/python3 apps/wb_buyer_authenticated_collect.py --tick --runtime-dir ' + str(runtime)
        journal, invocation_reader, reset_reader = _buyer_journal, _buyer_invocation, _buyer_reset_terminal
    else:
        if unit not in GUARDED_SERVICE_SPECS:
            raise RuntimeError('formula resume guarded service is not approved')
        path, source_hash, description, arguments = GUARDED_SERVICE_SPECS[unit]
        sources = {k:v for k,v in BUYER_GUARD_SOURCES.items() if k != 'apps/wb_buyer_authenticated_collect.py'}
        sources[path] = source_hash
        script = path if unit == OBSERVER_UNIT else str(Path(plan['app_dir']) / path)
        argv = '/usr/bin/python3 ' + script + ' ' + arguments.format(runtime=runtime)
        journal = lambda boot, start, stop: _service_journal(unit, boot, start, stop)
        invocation_reader = lambda: _service_invocation(unit)
        reset_reader = lambda: _service_reset_terminal(unit)
    state = load(runtime, plan['operation_id'])
    held = barrier.barrier_status(runtime)
    if (not state or state['plan'] != plan or state['phase'] not in {'restoring', 'committed'}
            or not held.get('active') or held.get('phase') != 'restoring'
            or not held.get('hold_confirmed') or held.get('window_kind') != 'maintenance_pause'
            or held.get('window_id') != plan['window_id']
            or held.get('plan_fingerprint') != plan['baseline_fingerprint']):
        raise RuntimeError('formula resume guarded service completion lacks original restoring authority')
    original = old['hold_readback']['units'][unit]
    actual = current['units'][unit]
    props = actual['properties']
    prior = original['properties']
    if (plan['held_service_states'][unit] != ['static', 'failed']
            or prior.get('Result') != 'exit-code' or prior.get('ExecMainStatus') != '1'
            or prior.get('ExecMainCode') != '1'
            or [actual['is_enabled'], actual['is_active']] != ['static', 'inactive']
            or any(props.get(k) != v for k, v in {
                'ActiveState': 'inactive', 'SubState': 'dead', 'MainPID': '0',
                'Result': 'success', 'ExecMainCode': '1', 'ExecMainStatus': '0'}.items())):
        raise RuntimeError('formula resume guarded service completion terminal state differs')
    timer = unit.removesuffix('.service') + '.timer'
    for units in (plan['baseline']['units'], current['units']):
        if [units[timer]['is_enabled'], units[timer]['is_active']] != ['enabled', 'active']:
            raise RuntimeError('formula resume guarded service original timer is not restored')
    app, directory = Path(plan['app_dir']), Path(plan['unit_directory'])
    if _bytes(directory / unit) != _bytes(app / ('artifacts/registry_upload_http_entrypoint/systemd/' + unit)):
        raise RuntimeError('formula resume guarded service fragment is not canonical')
    if unit == OBSERVER_UNIT:
        if props.get('FragmentPath') != str(directory / unit) or props.get('DropInPaths') != '':
            raise RuntimeError('formula resume observer loaded fragment differs')
        _observer_directory(app)
    if _hash(_bytes(app / ADMISSION_SOURCE, 16 * 1024 * 1024)) in JOURNALED_GUARD_SOURCES[ADMISSION_SOURCE]:
        sources = {**sources, **JOURNALED_GUARD_SOURCES}
    verified_hashes = {}
    for path, expected in sources.items():
        reviewed_hashes = expected if isinstance(expected, tuple) else (expected,)
        actual_hash = _hash(_bytes(app / path, 16 * 1024 * 1024))
        if actual_hash not in reviewed_hashes:
            raise RuntimeError('formula resume guarded service admission source differs')
        verified_hashes[path] = actual_hash
    records = _loaded_records(props.get('ExecStart'), 'ExecStart')
    if len(records) != 1 or records[0] != ('/usr/bin/python3',
            argv, 'no'):
        raise RuntimeError('formula resume guarded service canonical command differs')
    terminal = re.search(r' ; start_time=\[([^]]+)\] ; stop_time=\[([^]]+)\] ; pid=([1-9][0-9]*) ; code=exited ; status=0 \}$', props['ExecStart'])
    reset_terminal = None
    if terminal is None and props['ExecStart'].endswith(' ; start_time=[n/a] ; stop_time=[n/a] ; pid=0 ; code=(null) ; status=0/0 }'):
        reset_terminal = reset_reader()
        terminal = (None, reset_terminal['ExecMainStartTimestamp'],
            reset_terminal['ExecMainExitTimestamp'], reset_terminal['ExecMainPID'])
    if terminal is None or props.get('ExecMainStartTimestamp') != terminal[1]:
        raise RuntimeError('formula resume guarded service terminal invocation differs')
    parse = lambda value: datetime.strptime(value, '%a %Y-%m-%d %H:%M:%S UTC').replace(tzinfo=timezone.utc)
    start, stop = int(parse(terminal[1]).timestamp()), int(parse(terminal[2]).timestamp())
    if current['units'][timer]['properties'].get('LastTriggerUSec') != terminal[1]:
        raise RuntimeError('formula resume guarded service terminal timer trigger differs')
    for key in ('started_at', 'confirmed_at'):
        if datetime.fromisoformat(held[key].replace('Z', '+00:00')).timestamp() > start:
            raise RuntimeError('formula resume guarded service completion predates original barrier')
    boot = _bytes(Path(proc_root) / 'sys/kernel/random/boot_id', 128).decode().strip()
    if re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', boot) is None:
        raise RuntimeError('formula resume guarded service boot identity differs')
    invocation = invocation_reader()
    if reset_terminal is not None and reset_terminal['InvocationID'] != invocation:
        raise RuntimeError('formula resume guarded service reset invocation differs')
    raw = journal(boot.replace('-', ''), start, stop)
    if not isinstance(raw, bytes) or len(raw) > 65536:
        raise RuntimeError('formula resume guarded service journal exceeds bound')
    def unique_object(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('duplicate journal key')
            result[key] = value
        return result
    def reject_constant(value):
        raise ValueError('non-JSON journal constant')
    try:
        events = [json.loads(line, object_pairs_hook=unique_object, parse_constant=reject_constant) for line in raw.splitlines()]
    except (ValueError, UnicodeError) as exc:
        raise RuntimeError('formula resume guarded service journal is malformed') from exc
    if len(events) != 4 or any(not isinstance(v, dict) for v in events):
        raise RuntimeError('formula resume guarded service complete unique journal invocation absent')
    messages = ['Starting ' + unit + ' - ' + description + '...',
        '{"status": "skipped_maintenance", "reason": "skipped_maintenance"}',
        unit + ': Deactivated successfully.', 'Finished ' + unit + ' - ' + description + '.']
    timestamps, monotonic, sequence = [], [], []
    for index, event in enumerate(events):
        service = index == 1
        expected_keys = {'MESSAGE', '_BOOT_ID', '_PID', '_SYSTEMD_UNIT', '__REALTIME_TIMESTAMP',
            '__CURSOR', '__MONOTONIC_TIMESTAMP', '__SEQNUM', '__SEQNUM_ID',
            '_SYSTEMD_INVOCATION_ID' if service else 'UNIT'}
        if set(event) != expected_keys or any(not isinstance(v, str) or len(v) > 2048 for v in event.values()):
            raise RuntimeError('formula resume guarded service journal selected shape differs')
        cursor = re.fullmatch(r's=([0-9a-f]{32});i=([0-9a-f]{1,16});b=([0-9a-f]{32});m=([0-9a-f]{1,16});t=([0-9a-f]{1,16});x=([0-9a-f]{1,16})', event['__CURSOR'])
        for key in ('__REALTIME_TIMESTAMP', '__MONOTONIC_TIMESTAMP', '__SEQNUM'):
            if re.fullmatch('[0-9]{1,20}', event[key]) is None or int(event[key]) >= 1 << 64:
                raise RuntimeError('formula resume guarded service journal numeric identity differs')
        if (cursor is None or cursor[1] != event['__SEQNUM_ID'] or cursor[3] != boot.replace('-', '')
                or int(cursor[2], 16) != int(event['__SEQNUM'])
                or int(cursor[4], 16) != int(event['__MONOTONIC_TIMESTAMP'])
                or int(cursor[5], 16) != int(event['__REALTIME_TIMESTAMP'])):
            raise RuntimeError('formula resume guarded service journal cursor identity differs')
        monotonic.append(int(event['__MONOTONIC_TIMESTAMP'])); sequence.append(int(event['__SEQNUM']))
        timestamp = event.get('__REALTIME_TIMESTAMP')
        if not isinstance(timestamp, str) or re.fullmatch('[0-9]{1,20}', timestamp) is None:
            raise RuntimeError('formula resume guarded service journal timestamp differs')
        timestamp = int(timestamp); timestamps.append(timestamp)
        if (not start * 1000000 <= timestamp < (stop + 1) * 1000000
                or event.get('_BOOT_ID') != boot.replace('-', '')
                or event.get('_PID') != (terminal[3] if service else '1')
                or event.get('_SYSTEMD_UNIT') != (unit if service else 'init.scope')
                or (service and event.get('_SYSTEMD_INVOCATION_ID') != invocation)
                or (not service and event.get('UNIT') != unit)
                or event.get('MESSAGE') != messages[index]):
            raise RuntimeError('formula resume guarded service journal native identity/outcome differs')
    if (timestamps != sorted(set(timestamps)) or monotonic != sorted(set(monotonic))
            or sequence != sorted(set(sequence)) or len({e['__SEQNUM_ID'] for e in events}) != 1):
        raise RuntimeError('formula resume guarded service journal invocation order differs')
    if reset_terminal is not None and (timestamps[0] // 1000000 != start or timestamps[-1] // 1000000 != stop):
        raise RuntimeError('formula resume guarded service reset terminal journal bounds differ')
    # A new timer invocation during the read cannot reuse the previous proof.
    if (invocation_reader() != invocation or systemd.unit_state(unit) != actual
            or systemd.unit_state(timer) != current['units'][timer]
            or barrier.barrier_status(runtime) != held):
        raise RuntimeError('formula resume guarded service journal readback changed')
    # Journal transport may consume five seconds. Do not return the pre-read
    # idle/control/unit sample if any other restored owner started meanwhile.
    fresh = pause.readback(runtime, systemd=systemd,
        activity_reader=activity_reader, proc_root=proc_root)
    if (fresh['controls'] != plan['baseline']['controls'] or not fresh['admission']['ready']
            or not fresh['admission']['idle'] or fresh['activity']['jobs']
            or fresh['writer_processes'] or fresh['live_services']
            or set(fresh['units']) != set(current['units'])
            or fresh['units'][unit] != actual):
        raise RuntimeError('formula resume guarded service post-journal idle/control proof changed')
    for name, before in current['units'].items():
        after = fresh['units'][name]
        if ([before['is_enabled'], before['is_active']] != [after['is_enabled'], after['is_active']]
                or not _same_unit_configuration(before, after)):
            raise RuntimeError('formula resume guarded service post-journal unit proof changed')
    if reset_terminal is not None and reset_reader() != reset_terminal:
        raise RuntimeError('formula resume guarded service reset terminal readback changed')
    if unit == OBSERVER_UNIT:
        _observer_directory(app)
    current.clear(); current.update(fresh)
    return dict(unit=unit, original_pair=['static', 'failed'], observed_pair=['static', 'inactive'],
        original_service_pair_restored=False, operation_id=plan['operation_id'],
        window_id=plan['window_id'], baseline_fingerprint=plan['baseline_fingerprint'],
        plan_fingerprint=plan['fingerprint'], expected_sha=plan['expected_sha'],
        boot_id=boot, invocation_id=invocation, pid=terminal[3], start=terminal[1], stop=terminal[2],
        journal_sha256=_hash(barrier._canonical_json(events).encode()),
        journal_events=events, source_hashes=verified_hashes)


def _observe(runtime, plan, systemd, activity_reader, proc_root, *, final=False, _completed_owner=None):
    old = pause.load_state(runtime)
    if (not old or old['window_id'] != plan['window_id'] or old['baseline'] != plan['baseline']
            or old['baseline_fingerprint'] != plan['baseline_fingerprint']):
        raise RuntimeError('formula resume original pause baseline/window differs')
    held_services = {u: [v['is_enabled'], v['is_active']] for u, v in
        (old.get('hold_readback') or {}).get('units', {}).items() if u.endswith('.service')}
    if held_services != plan.get('held_service_states') or set(held_services) != {
            u for u in plan['baseline']['units'] if u.endswith('.service')}:
        raise RuntimeError('formula resume exact held service-state proof differs')
    current = pause.readback(runtime, systemd=systemd, activity_reader=activity_reader, proc_root=proc_root)
    if (current['controls'] != plan['baseline']['controls'] or not current['admission']['ready']
            or not current['admission']['idle'] or current['activity']['jobs']
            or current['writer_processes'] or current['live_services']):
        raise RuntimeError('formula resume raw controls/idle writer proof differs')
    completions, proven_units = {}, {}
    for unit, original in plan['baseline']['units'].items():
        actual = current['units'][unit]
        if unit != UNIT and not (unit == COMPLAINTS_UNIT and plan.get('target_kind') == COMPLAINTS_TARGET):
            try:
                same = _same_unit_configuration(original, actual, original_is_baseline=True)
            except RuntimeError as exc:
                raise RuntimeError('formula resume foreign unit configuration differs: ' + unit) from exc
            if not same:
                raise RuntimeError('formula resume foreign unit configuration differs: ' + unit)
        if unit.endswith('.timer'):
            pair = [original['is_enabled'], original['is_active']]
            allowed_enabled = {pair[0]} if final else {'disabled', pair[0]}
            allowed_active = {pair[1]} if final else {'inactive', pair[1]}
            if actual['is_enabled'] not in allowed_enabled or actual['is_active'] not in allowed_active:
                raise RuntimeError('formula resume timer state is outside exact restore: ' + unit)
        elif [actual['is_enabled'], actual['is_active']] != held_services[unit]:
            if unit != BUYER_UNIT and unit not in GUARDED_SERVICE_SPECS:
                raise RuntimeError('formula resume held service enabled/activity differs: ' + unit)
            completions[unit] = _guarded_service_completion(
                runtime, plan, old, current, systemd, activity_reader, proc_root, unit=unit)
            proven_units[unit] = current['units'][unit]
    for unit, proof in completions.items():
        if (current['units'][unit] != proven_units[unit]
                or (_buyer_invocation() if unit == BUYER_UNIT else _service_invocation(unit)) != proof['invocation_id']):
            raise RuntimeError('formula resume guarded service changed during another proof')
    if completions:
        current['guarded_service_completions'] = completions
    app, directory = Path(plan['app_dir']), Path(plan['unit_directory'])
    authority = _authority(runtime, plan['operation_id'], plan['window_id'], plan['expected_sha'], app, directory, systemd,
        _completed_owner=_completed_owner)
    if authority != plan['authority'] or _target_delta(runtime, plan['baseline'], current, app, directory,
            authority, plan.get('target_kind', FORMULA_TARGET),
            preceding_claim=plan['delta'].get('preceding_formula_claim') if _completed_owner is not None else None) != plan['delta']:
        raise RuntimeError('formula resume exact deployment/configuration proof changed')
    return old, current


def preview(runtime_dir, *, operation_id, window_id, expected_sha, app_dir, target_kind=FORMULA_TARGET,
            unit_directory=Path('/etc/systemd/system'), systemd, activity_reader, proc_root=Path('/proc')):
    runtime, app, directory = Path(runtime_dir).resolve(), Path(app_dir).absolute(), Path(unit_directory).absolute()
    _path(runtime, operation_id)
    schedule.assert_no_partial_transition(runtime)
    assert_no_partial_transition(runtime)
    old = pause.load_state(runtime)
    held = barrier.barrier_status(runtime)
    if (not old or old['phase'] != 'held' or old['window_id'] != window_id
            or not held.get('active') or held.get('phase') != 'held' or not held.get('hold_confirmed')
            or held.get('window_kind') != 'maintenance_pause' or held.get('window_id') != window_id
            or held.get('plan_fingerprint') != old['baseline_fingerprint']):
        raise RuntimeError('formula resume requires exact held pause/barrier')
    current = pause.readback(runtime, systemd=systemd, activity_reader=activity_reader, proc_root=proc_root)
    if not current['quiet']:
        raise RuntimeError('formula resume preview requires complete held quiet proof')
    authority = _authority(runtime, operation_id, window_id, expected_sha, app, directory, systemd)
    if authority['owner']['baseline_fingerprint'] != old['baseline_fingerprint']:
        raise RuntimeError('formula resume deploy owner baseline differs')
    plan = dict(schema_version=PLAN_SCHEMA, operation_id=operation_id, window_id=window_id,
        runtime_dir=str(runtime), app_dir=str(app), unit_directory=str(directory), expected_sha=expected_sha,
        baseline=old['baseline'], baseline_fingerprint=old['baseline_fingerprint'], authority=authority,
        held_service_states={u: [v['is_enabled'], v['is_active']] for u, v in old['hold_readback']['units'].items()
            if u.endswith('.service')},
        delta=_target_delta(runtime, old['baseline'], current, app, directory, authority, target_kind))
    if target_kind != FORMULA_TARGET:
        plan['target_kind'] = target_kind
    _observe(runtime, plan, systemd, activity_reader, proc_root)
    plan['fingerprint'] = pause.fingerprint(plan)
    from packages.application import business_data_held_formula as held_formula
    held_formula.verify_cancelled_preview(runtime, plan, app, directory)
    return plan


def prove_committed(runtime, operation_id, *, systemd, activity_reader, proc_root=Path('/proc')):
    state = load(runtime, operation_id)
    if not state or state['phase'] not in {'committed', 'released'}:
        raise RuntimeError('formula resume committed transition is absent')
    old, current = _observe(runtime, state['plan'], systemd, activity_reader, proc_root, final=True)
    receipt = state.get('receipt') or {}
    if receipt.get('guarded_service_completions', {}) != current.get('guarded_service_completions', {}):
        raise RuntimeError('formula resume retained guarded service completion differs')
    if (receipt.get('schema_version') != RECEIPT_SCHEMA or receipt.get('status') != 'restored'
            or receipt.get('exact_target_state_restored') is not True or receipt.get('exact_prior_state_restored') is not False
            or receipt.get('operation_id') != operation_id or receipt.get('target_fingerprint') != state['plan']['fingerprint']
            or receipt.get('baseline_fingerprint') != old['baseline_fingerprint']
            or receipt.get('expected_sha') != state['plan']['expected_sha']
            or receipt.get('window_id') != old['window_id'] or receipt.get('delta') != state['plan']['delta']
            or receipt.get('control_signature') != pause.fingerprint(current['controls'])):
        raise RuntimeError('formula resume committed receipt differs')
    if set(receipt.get('units') or {}) != set(current['units']):
        raise RuntimeError('formula resume committed unit inventory differs')
    for unit, actual in current['units'].items():
        saved = (receipt.get('units') or {}).get(unit) or {}
        if not _same_unit_configuration(saved, actual):
            raise RuntimeError('formula resume committed unit receipt differs')
        if unit.endswith('.timer') and [saved.get('is_enabled'), saved.get('is_active')] != [actual['is_enabled'], actual['is_active']]:
            raise RuntimeError('formula resume committed timer receipt differs')
    return state, old, current


def prove_recorded_release(state, released_barrier):
    """Dated release evidence only. No current source, owner, service or idle read.

    After admission opens, legitimate work can change every live observation.
    This historical proof finishes metadata only, never re-restores/re-releases.
    """
    plan, receipt = state['plan'], state.get('receipt') or {}
    if (state['phase'] not in {'committed', 'released'}
            or receipt.get('schema_version') != RECEIPT_SCHEMA or receipt.get('status') != 'restored'
            or receipt.get('exact_target_state_restored') is not True or receipt.get('exact_prior_state_restored') is not False
            or receipt.get('operation_id') != plan['operation_id'] or receipt.get('window_id') != plan['window_id']
            or receipt.get('baseline_fingerprint') != plan['baseline_fingerprint']
            or receipt.get('target_fingerprint') != plan['fingerprint'] or receipt.get('expected_sha') != plan['expected_sha']
            or receipt.get('delta') != plan['delta']
            or not receipt.get('captured_at')
            or receipt.get('control_signature') != pause.fingerprint(plan['baseline']['controls'])):
        raise RuntimeError('formula resume historical receipt binding differs')
    proof = released_barrier or {}
    restore = proof.get('restore') or {}
    if (proof.get('schema_version') != barrier.SCHEMA_VERSION or proof.get('phase') != 'released'
            or proof.get('active') is not False or not proof.get('hold_confirmed')
            or proof.get('window_kind') != 'maintenance_pause' or proof.get('window_id') != plan['window_id']
            or proof.get('plan_fingerprint') != plan['baseline_fingerprint'] or proof.get('released_by') != state['actor']
            or not proof.get('released_at') or proof.get('state_fingerprint') != barrier._fingerprint(
                {k: v for k, v in proof.items() if k != 'state_fingerprint'})
            or restore.get('status') != 'restored' or restore.get('target_kind') != plan.get('target_kind', FORMULA_TARGET)
            or restore.get('exact_target_state_restored') is not True or restore.get('exact_prior_state_restored') is not False
            or restore.get('operation_id') != plan['operation_id'] or restore.get('target_fingerprint') != plan['fingerprint']
            or restore.get('readback_fingerprint') != barrier._fingerprint(receipt)):
        raise RuntimeError('formula resume exact historical barrier release differs')
    return receipt


def _complete_bookkeeping(runtime, state, released_barrier, fault):
    receipt = prove_recorded_release(state, released_barrier)
    old = pause.load_state(runtime)
    plan = state['plan']
    if (not old or old['window_id'] != plan['window_id'] or old['baseline'] != plan['baseline']
            or old['baseline_fingerprint'] != plan['baseline_fingerprint']):
        raise RuntimeError('formula resume original baseline changed before release bookkeeping')
    if old.get('restore_readback') != receipt:
        raise RuntimeError('formula resume retained pause receipt differs before bookkeeping')
    if old['phase'] != 'restored':
        if old['phase'] not in {'held', 'restoring'}:
            raise RuntimeError('formula resume original pause phase differs')
        old.update(phase='restored', restore_readback=receipt)
        pause.save_state(runtime, old, 'formula_target_released')
    fault('pause_restored')
    state.update(phase='released', release_proof=released_barrier)
    _save(runtime, state, 'released')
    return receipt


def _retain_pause_receipt(runtime, state, old):
    """Native wakeup reads this exact proof immediately after admission opens."""
    plan, receipt = state['plan'], state['receipt']
    if (old['window_id'] != plan['window_id'] or old['baseline'] != plan['baseline']
            or old['baseline_fingerprint'] != plan['baseline_fingerprint']
            or old['phase'] not in {'held', 'restoring'}):
        raise RuntimeError('formula resume pre-release pause binding differs')
    retained = old.get('restore_readback')
    if retained is not None and retained != receipt:
        raise RuntimeError('formula resume retained pause receipt differs')
    if retained is None:
        old['restore_readback'] = receipt
        # Phase/baseline remain original until release. This is the same native
        # proof-before-release ordering as ordinary exact-prior resume.
        pause.save_state(runtime, old, 'formula_target_receipt_retained')


def apply(runtime_dir, *, reviewed_plan, expected_fingerprint, actor, reason,
          systemd, activity_reader, proc_root=Path('/proc'), _fault=None):
    runtime, plan = Path(runtime_dir).resolve(), reviewed_plan
    actor = barrier._validate_actor(actor)
    if not str(reason).strip() or len(reason) > 1000:
        raise RuntimeError('formula resume audited bounded reason required')
    if (plan.get('schema_version') != PLAN_SCHEMA or plan.get('runtime_dir') != str(runtime)
            or plan.get('fingerprint') != expected_fingerprint or expected_fingerprint != pause.fingerprint(
                {k: v for k, v in plan.items() if k != 'fingerprint'})):
        raise RuntimeError('formula resume reviewed plan differs')
    fault = _fault or (lambda point: None)
    state = load(runtime, plan['operation_id'])
    if state and (state['plan'] != plan or state['actor'] != actor):
        raise RuntimeError('formula resume same-operation identity differs')
    if state and state['phase'] == 'released':
        # A later lawful window/deploy/cycle is independent. Return the saved
        # dated receipt, not a false claim about current timers/configuration.
        return prove_recorded_release(state, state.get('release_proof'))
    with pause._ExclusiveRestoreLock(runtime):
        schedule.assert_no_partial_transition(runtime)
        assert_no_partial_transition(runtime, recovering_operation=plan['operation_id'])
        state = load(runtime, plan['operation_id'])
        if state and (state['plan'] != plan or state['actor'] != actor):
            raise RuntimeError('formula resume same-operation identity differs')
        if state and state['phase'] == 'released':
            return prove_recorded_release(state, state.get('release_proof'))
        # No admission/owner/runtime read once the exact barrier was released.
        # New-pause admission is blocked until this bookkeeping is durable.
        released = barrier._load_state(runtime)
        if state and released and released.get('phase') == 'released':
            return _complete_bookkeeping(runtime, state, released, fault)
        if not state:
            fresh = preview(runtime, operation_id=plan['operation_id'], window_id=plan['window_id'],
                target_kind=plan.get('target_kind', FORMULA_TARGET),
                expected_sha=plan['expected_sha'], app_dir=Path(plan['app_dir']), unit_directory=Path(plan['unit_directory']),
                systemd=systemd, activity_reader=activity_reader, proc_root=proc_root)
            if fresh != plan:
                raise RuntimeError('formula resume target changed after preview')
            with barrier._BarrierLock(runtime):
                held = barrier.barrier_status(runtime)
                if not held.get('active') or held.get('phase') != 'held' or held.get('window_id') != plan['window_id']:
                    raise RuntimeError('formula resume held binding changed before intent')
                state = dict(schema_version=STATE_SCHEMA, plan=plan, phase='prepared', actor=actor, reason=reason)
                _save(runtime, state, 'prepared')
            fault('prepared')
        old, current = _observe(runtime, plan, systemd, activity_reader, proc_root)
        held = barrier.barrier_status(runtime)
        if (held.get('window_id') != plan['window_id'] or held.get('plan_fingerprint') != plan['baseline_fingerprint']
                or held.get('window_kind') != 'maintenance_pause' or not held.get('hold_confirmed')
                or held.get('phase') not in {'held', 'restoring', 'released'}):
            raise RuntimeError('formula resume exact barrier identity differs')
        if held.get('active') and state['phase'] not in {'committed', 'released'}:
            state['phase'] = 'restoring'; _save(runtime, state, 'restoring')
            barrier.mark_barrier_restoring(runtime, window_id=plan['window_id'], plan_fingerprint=plan['baseline_fingerprint'])
            for unit in pause.TIMERS:
                _observe(runtime, plan, systemd, activity_reader, proc_root)
                wanted = plan['baseline']['units'][unit]
                for field, positive, negative in (('is_enabled', 'enable', 'disable'), ('is_active', 'start', 'stop')):
                    _observe(runtime, plan, systemd, activity_reader, proc_root)
                    actual = systemd.unit_state(unit)
                    if actual[field] != wanted[field]:
                        action = positive if wanted[field] in {'enabled', 'active'} else negative
                        result = systemd._run([action, unit])
                        if result is not None and result.returncode != 0:
                            raise RuntimeError('formula resume timer command indeterminate/failed')
                        fault('timer:' + action + ':' + unit)
                        observed = systemd.unit_state(unit)
                        if observed[field] != wanted[field]:
                            raise RuntimeError('formula resume timer command readback differs')
                        _observe(runtime, plan, systemd, activity_reader, proc_root)
            old, after = _observe(runtime, plan, systemd, activity_reader, proc_root, final=True)
            state['receipt'] = dict(schema_version=RECEIPT_SCHEMA, status='restored', exact_target_state_restored=True,
                exact_prior_state_restored=False, operation_id=plan['operation_id'], window_id=plan['window_id'],
                baseline_fingerprint=plan['baseline_fingerprint'], target_fingerprint=plan['fingerprint'],
                expected_sha=plan['expected_sha'], delta=plan['delta'], control_signature=pause.fingerprint(after['controls']),
                units=after['units'], captured_at=pause.now_iso(), skipped_cycles_replayed=False)
            if after.get('guarded_service_completions'):
                state['receipt']['guarded_service_completions'] = after['guarded_service_completions']
            state['phase'] = 'committed'; _save(runtime, state, 'committed'); fault('committed')
        # A missing/released barrier cannot grant authority to finish partial work.
        state, old, current = prove_committed(runtime, plan['operation_id'], systemd=systemd,
            activity_reader=activity_reader, proc_root=proc_root)
        _retain_pause_receipt(runtime, state, old)
        fault('receipt_retained')
        barrier.release_formula_target_barrier(runtime, operation_id=plan['operation_id'], actor=actor, reason=reason,
            systemd=systemd, activity_reader=activity_reader, proc_root=proc_root)
        fault('barrier_released')
        return _complete_bookkeeping(runtime, state, barrier._load_state(runtime), fault)
