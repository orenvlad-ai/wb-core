"""Resume yesterday under the normal cycle's exclusive admission.

Older dates and manual replays never enter here. No WB client, extra queue
or detached process. Missing reports are gathered by the normal source stage
with protection for already accepted inputs. A missing projection, in
contrast, can be recovered directly from its accepted candidate.
"""
from dataclasses import asdict
from datetime import date, timedelta
import json
from pathlib import Path

from packages.application.day_publication import (DayChanged, DayPublication, PARTS,
    READY_FIELDS, reserve_history, reserve_ready, status)
from packages.application.day_publication_readback import (
    _ready, destination, history_operation_versions, hold, prepared_ready_absent)
from packages.application.owned_history_worker_capability import fingerprint
from packages.application.ready_publication import canonical, digest, readonly


def _matches(versions, expected):
    return bool(expected) and all(expected.get(k) and versions.get(k) == expected[k] for k in READY_FIELDS)


def _prior_retained_config(config, active, original):
    """Rebuild exactly one predecessor, retaining paths, budget and every unrelated byte."""
    from packages.application.sheet_vitrina_v1_cycle import CycleHistoryConfig
    from packages.application.web_vitrina_history_live_adapter import _ready_dependency
    if not isinstance(config, CycleHistoryConfig):
        return False
    raw = config.runtime_contract.read_text()
    contract = json.loads(raw)
    transition = contract.get('retained_accounting_target_transition', {})
    epoch = config.formula_epoch
    if (not isinstance(transition, dict) or transition.get('to') != epoch
            or contract.get('candidate_root') != str(config.candidate_root)
            or raw != json.dumps(contract, ensure_ascii=False, indent=2) + '\n'
            or active != digest(canonical({**asdict(config), 'contract_digest': digest(raw)}))):
        return False
    dependency = _ready_dependency(epoch, contract)
    if dependency == epoch:
        return False
    del contract['retained_accounting_target_transition']
    contract['formula_epoch'] = transition['from']
    contract['formula_code_hashes'].update(transition['previous_hashes'])
    if _ready_dependency(transition['from'], contract) != dependency:
        return False
    previous = json.dumps(contract, ensure_ascii=False, indent=2) + '\n'
    return original == digest(canonical({**asdict(config), 'formula_epoch': transition['from'],
                                         'contract_digest': digest(previous)}))


class CycleRecovery:
    def __init__(self, entry, store, receipt, config):
        self.entry, self.store, self.receipt, self.config = entry, store, receipt, config
        self.runtime = entry.runtime
        self.root = Path(config.candidate_root) / 'history'
        self.service = DayPublication(self.runtime, self.root, now=entry.now_factory,
                                      read_inputs=entry.day_publication_inputs)

    def _prior_history_absence(self, op, body, receipt, active):
        """A failed initial portion can only prove absence across this transition."""
        day, part = op['day'], op['part']
        owner = receipt['cycle_id']
        original = receipt.get('history_config_fingerprint')
        proof = receipt.get('day_publication', {}).get(part, {})
        versions = receipt.get('final_versions', {})
        stages = receipt.get('stages', [])
        code = 'history_completion_portion_failed'
        if (op.get('initial') is not True or op['target'] != 'history' or op['operation_id'] != owner
                or receipt['status'] != 'failed' or receipt.get('error_code') != code
                or not stages or stages[-1].get('stage') != 'rolling14'
                or stages[-1].get('status') != 'failed' or stages[-1].get('error_code') != code
                or stages[-1].get('versions') or proof.get('confirmed_at')
                or proof.get('reason') != 'delivery_outcome_unknown'
                or proof.get('history_intent') != fingerprint(op) or proof.get('day') != day
                or proof.get('operation_id') != owner or proof.get('revision') != op['revision']
                or not _matches(versions, op['ready']) or op['ready']['as_of_date'] != day
                or any(k.startswith('history_') for k in versions)
                or self.receipt.get('status') != 'running'
                or self.receipt.get('history_config_fingerprint') != active
                or self.receipt.get('business_date') != receipt['business_date']
                or not _prior_retained_config(self.config, active, original)):
            return None
        with hold(self.runtime, self.root), readonly(self.runtime.db_path) as conn:
            if destination(conn, self.runtime, self.root, day) != op['before']:
                return None
            ready = op['ready']
            pin, _ = _ready(conn, day, ready['publication_operation_id'], ready['publication_attempt_id'],
                            accepted=body['accepted'])
            if all(pin[k] == ready[k] for k in ('bundle_version', 'snapshot_id', 'refreshed_at')):
                return dict(operation=op, terminal=True, outcome='absent')
        return None

    def readback(self, op):
        """An absent file, missing cycle or expired timeout is not a negative receipt."""
        day, part = op['day'], op['part']
        body = status(self.runtime, day, part)
        if not body or body.get('pending') != op or body['accepted']['revision'] != op['revision']:
            return None
        owner = body['operation_id'] if op.get('initial') else op.get('cycle_owner')
        if not owner:
            return None
        receipt = self.store.read(owner)
        if (not receipt or receipt.get('cycle_id') != owner or receipt.get('recovery_as_of_date')
                or receipt.get('business_date') != (date.fromisoformat(day) + timedelta(days=1)).isoformat()):
            return None
        active = self.config.fingerprint()
        if receipt.get('history_config_fingerprint') != active:
            return self._prior_history_absence(op, body, receipt, active)
        unissued = False
        if op.get('initial'):
            if receipt['status'] not in {'failed', 'interrupted', 'degraded', 'complete'}:
                return None
            versions = receipt.get('final_versions', {})
            stage = {s['stage']: s for s in receipt['stages']}
            last = stage.get('rolling14', {})
            if op['target'] == 'history':
                marker = receipt.get('day_publication', {}).get(part, {}).get('history_intent')
                if op['operation_id'] != owner or (marker is not None and marker != fingerprint(op)):
                    return None
            history_not_started = last.get('status') == 'pending' and not last.get('started_at')
        else:
            result = receipt.get('day_recovery', {}).get(op['operation_id'])
            if result is None:
                # The pending CAS precedes deliver(). That method durably
                # records the operation before invoking either writer.
                if receipt.get('day_recovery') or receipt['status'] not in {'failed', 'interrupted'}:
                    return None
                unissued = True
                result = {}
            elif (result.get('target') != op['target'] or result.get('revision') != op['revision']
                    or ('intent' in result and result['intent'] != fingerprint(op))):
                return None
            if not result.get('finished') and receipt['status'] not in {'failed', 'interrupted', 'degraded', 'complete'}:
                return None
            versions = result.get('versions', {})
            history_not_started = op['target'] == 'ready'
        with hold(self.runtime, self.root, create=True), readonly(self.runtime.db_path) as conn:
            dest = destination(conn, self.runtime, self.root, day)
            if dest['database'] != op['before']['database']:
                return None
            response = dict(operation=op, terminal=True)
            if op['target'] == 'ready':
                operation = op['operation_id']
                rows = conn.execute('''SELECT attempt_id,state,ready_required FROM
                    sheet_vitrina_v1_ready_publications WHERE operation_id=? LIMIT 2''', (operation,)).fetchall()
                if not rows and dest == op['before']:
                    return dict(response, outcome='absent')
                if unissued:
                    return None
                if (len(rows) == 1 and rows[0][1] == 'prepared' and dest == op['before']
                        and receipt['status'] in {'failed', 'interrupted'}
                        and prepared_ready_absent(conn, self.runtime, op)):
                    return dict(response, outcome='absent', prepared_ready=True)
                if len(rows) != 1 or tuple(rows[0][1:]) != ('complete', 1):
                    return None
                attempt = rows[0][0]
                pin, _ = _ready(conn, day, operation, attempt, accepted=body['accepted'])
                ready = dict(as_of_date=day, publication_operation_id=operation, publication_attempt_id=attempt,
                             **{k: pin[k] for k in ('bundle_version', 'snapshot_id', 'refreshed_at')})
                if not _matches(versions, ready):
                    versions = ready
                return dict(response, outcome='applied', versions=versions,
                            history_not_started=history_not_started)
            if any(versions.get(k, v) != v for k, v in op['ready'].items()):
                return None
            current, before = dest['current'], op['before']['current']
            edition_id = current['pointer']['current'] if current else None
            base = before['pointer']['current'] if before else None
            if (not unissued and edition_id and edition_id != base
                    and versions.get('history_edition_id', edition_id) == edition_id):
                # A newly switched edition must name our operation even when
                # a receipt contains an otherwise identical set of versions.
                observed = history_operation_versions(self.root, op, owner, current)
                if observed and all(versions.get(k, v) == v for k, v in observed.items()):
                    return dict(response, outcome='applied', versions=observed)
                return None
            if versions.get('history_edition_id') or versions.get('history_day_binding'):
                if (_matches(versions, op['ready']) and versions.get('history_edition_id')
                        and versions.get('history_day_binding')):
                    return dict(response, outcome='applied', versions=versions)
                return None
            # Only the matching terminal owner with an unchanged destination
            # can prove that no active pointer was moved. In-progress portions
            # are recovered by the native worker under its own pending proof.
            if dest == op['before'] and receipt['status'] in {'failed', 'interrupted'}:
                return dict(response, outcome='absent')
        return None

    def _owner(self):
        from packages.application.registry_upload_http_entrypoint import RegistryUploadHttpEntrypoint
        return RegistryUploadHttpEntrypoint._cycle_owned_worker_identity(self.entry, self.receipt)

    def deliver(self, op, accepted):
        from apps.web_vitrina_history_candidate_build import build_owned_cycle_history
        owner = self._owner()
        day, part = op['day'], op['part']
        self.service._today(day, part)
        b = status(self.runtime, day, part)
        with hold(self.runtime, self.root, create=True), readonly(self.runtime.db_path) as conn:
            if (not b or b.get('pending') != op or op['cycle_owner'] != self.receipt['cycle_id']
                    or b['accepted'] != accepted or destination(conn, self.runtime, self.root, day) != op['before']):
                raise DayChanged('day_delivery_superseded')
            self.service._guard(conn, b)
            if op['target'] == 'ready':
                plan = self.entry.day_publication_inputs.candidate(conn, day, part)
                if not plan or plan.as_of_date != day or plan.metadata['day_publication']['parts'][part] != op['revision']:
                    raise DayChanged('day_delivery_candidate_changed')
            else:
                ready = op['ready']
                pin, _ = _ready(conn, day, ready['publication_operation_id'], ready['publication_attempt_id'],
                                accepted=accepted)
                if any(pin[k] != ready[k] for k in ('bundle_version','snapshot_id','refreshed_at')):
                    raise DayChanged('day_ready_changed')
        data = dict(target=op['target'], revision=op['revision'], intent=fingerprint(op))
        self.receipt.setdefault('day_recovery', {})[op['operation_id']] = data
        self.store.write(self.receipt)
        if op['target'] == 'ready':
            with reserve_ready(day, op['operation_id']):
                versions, _ = self.entry._cycle_publish_dated_ready(plan,
                    expected_business_date=self.receipt['business_date'])
        else:
            with reserve_history(self.receipt, op):
                proof = build_owned_cycle_history(runtime=self.runtime, config=self.config, cycle_owner=owner,
                                                  now=self.entry.now_factory())
            versions = dict(ready, **{'history_' + k: str(v) for k,v in proof.items()})
        data.update(versions=versions, finished=True)
        self.store.write(self.receipt)

    def run(self, day):
        # Resolve both consumers of each original write *before* attempting
        # any repair. A second consumer cannot send to a changed destination.
        result = {}
        for part in PARTS:
            body = status(self.runtime, day, part)
            if not body or body.get('confirmed_at') or not body.get('pending'):
                continue
            try:
                self.service._today(day, part)
                body = self.service._resolve(body, self.readback)
                result[part] = body['reason'] or 'confirmed'
            except (OSError, ValueError, KeyError, TypeError) as exc:
                result[part] = type(exc).__name__
        if any((status(self.runtime, day, p) or {}).get('pending') for p in PARTS):
            return result
        for part in PARTS:
            body = status(self.runtime, day, part)
            if not body or body.get('confirmed_at') or body['accepted']['reason']:
                continue
            try:
                actions = self.service.due(day, part)
                versions = body.get('versions', {})
                if actions and actions[0]['action'] == 'verify' and versions.get('history_day_binding'):
                    body = self.service.verify(day, part, operation_id=body['operation_id'], versions=versions)
                elif actions and actions[0]['action'] == 'deliver':
                    try:
                        self._owner()  # Do not reserve a delivery without an admitted sender.
                    except RuntimeError:
                        result[part] = body['reason']
                        break
                    body = self.service.recover(day, part, versions=versions, readback=self.readback,
                        deliver=self.deliver, limit=2, cycle_owner=self.receipt['cycle_id'])
                    result[part] = body['reason'] or 'confirmed'
                    break  # Shared destinations. A following stage must read a new pin.
                result[part] = body['reason'] or 'confirmed'
            except (OSError, ValueError, KeyError, TypeError) as exc:
                result[part] = type(exc).__name__
        return result
