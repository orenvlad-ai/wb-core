"""Guarded immutable rating source installation and exact archive cell CAS."""
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import os
from pathlib import Path
import stat
import time
import uuid

from apps.production_apply_contract import AmbiguousSubmit
from apps.production_apply_launcher import validate_operation
from apps.web_vitrina_management_history import WebVitrinaManagementHistoryAdapter
from apps.web_vitrina_web_source_publication import _held_binding, digest, durable_json
from apps.web_vitrina_history_candidate_build import finished_builder_slot, runtime_storage_admission
from packages.application.rating_star_history import load_rating_star_history, rating_star_history_path
from packages.application.rating_star_history_repair import plan_repair, publish_repair, verify_retained
from packages.application.web_vitrina_history_store import HistoryStore, _atomic
from packages.application.web_vitrina_history_compiler import dates_between

CONTRACT_PATH = Path('artifacts/registry_upload_http_entrypoint/input/web_vitrina_history_runtime.json')
BUDGET_SECONDS = 600  # 55 saved days: local copy/verify/CAS 15.4s, retained readback 8.0s.
_HELD_RATING = ContextVar('held_rating_history', default=None)


def require_held_rating_history(runtime):
    authority = _HELD_RATING.get()
    if not authority or authority[:2] != (os.getpid(), Path(runtime).resolve()):
        raise ValueError('rating-history-held-owner-required')
    if _held_binding(Path(runtime), authority[2]) != authority[3]:
        raise ValueError('rating-history-held-window-changed')
    return authority[3]


def file_digest(path):
    return 'sha256:'+hashlib.sha256(path.read_bytes()).hexdigest()


def immutable_install(path, raw):
    """No replace: a conflicting prior source is never overwritten."""
    if path.exists():
        if path.read_bytes() != raw:
            raise ValueError('rating-history-source-already-installed-different')
        return
    temporary = path.with_name('.rating-history-install-'+uuid.uuid4().hex)
    try:
        with os.fdopen(os.open(temporary, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o400), 'wb') as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, path)
        descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        temporary.unlink(missing_ok=True)


class RatingStarHistoryAdapter:
    def targets(self, request, operation_id):
        validate_operation(operation_id)
        if request.get('phase') not in {'install_source', 'repair_history', 'rollback_history', 'rollback_source'}:
            raise ValueError('rating-history-phase-invalid')
        runtime, _ = WebVitrinaManagementHistoryAdapter().target(request)
        contract_path = runtime.parent/'app'/CONTRACT_PATH
        if Path(request['runtime_contract']).resolve() != contract_path.resolve():
            raise ValueError('rating-history-contract-path-invalid')
        if file_digest(contract_path) != request['runtime_contract_sha256']:
            raise ValueError('rating-history-contract-drift')
        contract = json.loads(contract_path.read_bytes())
        root = Path(contract['candidate_root'])
        if root != root.resolve() or root.is_relative_to(runtime):
            raise ValueError('rating-history-root-invalid')
        journal = runtime/'evidence'/(operation_id+'.rating-history-before.json')
        return runtime, HistoryStore(root/'history'), HistoryStore(root/('rating-repair-'+operation_id)), journal, contract_path, contract

    def material(self, request, operation_id, runtime):
        path = rating_star_history_path(runtime)
        if request['phase'] == 'install_source':
            staged = runtime/'evidence'/(operation_id+'.rating-star-history.input.json')
            if (Path(request['source_path']) != staged or staged.resolve() != staged
                    or not stat.S_ISREG(staged.stat().st_mode) or staged.stat().st_mode & 0o077):
                raise ValueError('rating-history-staged-source-invalid')
            path = staged
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 8*1024**2:
            raise ValueError('rating-history-source-path-invalid')
        raw = path.read_bytes()
        if 'sha256:'+hashlib.sha256(raw).hexdigest() != request['source_sha256']:
            raise ValueError('rating-history-source-drift')
        document = load_rating_star_history(path)
        if path.read_bytes() != raw:
            raise ValueError('rating-history-source-drift')
        dates = dates_between(request['date_from'], request['date_to'])
        if request['date_from'] != '2026-10-05' or dates != sorted(document['days']):
            raise ValueError('rating-history-source-date-scope-invalid')
        return raw, document, dates

    def original(self, request, runtime, *, prefix='original'):
        operation = validate_operation(request[prefix+'_operation_id'])
        saved = json.loads((runtime/'evidence'/(operation+'.rating-history-before.json')).read_bytes())
        if saved['request_sha256'] != request[prefix+'_request_sha256']:
            raise ValueError('rating-history-original-request-unbound')
        return saved['plan']

    def rollback_plan(self, request, runtime, source):
        original = self.original(request, runtime)
        pointer = source._current()
        if rating_star_history_path(runtime).is_symlink():
            raise ValueError('rating-history-source-path-invalid')
        source_hash = file_digest(rating_star_history_path(runtime))
        if source_hash != request['source_sha256']:
            raise ValueError('rating-history-source-drift')
        if request['phase'] == 'rollback_history':
            if original.get('claim', {}).get('source_sha256') != source_hash:
                raise ValueError('rating-history-original-repair-unbound')
            verify_retained(source, original, source.edition(pointer['current']), deadline=time.monotonic()+BUDGET_SECONDS)
            if pointer['current'] != request['expected_repaired_edition']:
                raise ValueError('rating-history-rollback-current-drift')
            # Do not erase any intervening publication, even one that retained
            # our objects. The exact forward edition has previous=base.
            from packages.application.rating_star_history_repair import repaired_edition
            from packages.application.web_vitrina_history_compiler import digest as content_digest
            base = original['claim']['base_edition_id']
            refs = dict(source.edition(base)['days'])
            refs.update({d: source.edition(pointer['current'])['days'][d] for d in original['patches']})
            expected = repaired_edition(source.edition(base), refs, original['claim'])
            if content_digest(expected) != pointer['current'] or pointer.get('previous') != base:
                raise ValueError('rating-history-rollback-later-publication')
            return {'phase': 'rollback_history', 'restore_edition': base, 'original': original,
                'prestate': {'pointer': pointer, 'pointer_sha256': file_digest(source.root/'CURRENT.json'), 'source_sha256': source_hash}}
        if original.get('phase') != 'install_source' or original['source_sha256'] != source_hash:
            raise ValueError('rating-history-original-install-unbound')
        bases = {original['prestate']['history_edition_id']}
        if 'repair_operation_id' in request:
            repair = self.original(request, runtime, prefix='repair')
            if repair.get('claim', {}).get('source_sha256') != source_hash:
                raise ValueError('rating-history-original-repair-unbound')
            bases.add(repair['claim']['base_edition_id'])
        if pointer['current'] != request['expected_base_edition'] or pointer['current'] not in bases:
            raise ValueError('rating-history-source-rollback-baseline-drift')
        if any(c.get('source_sha256') == source_hash for c in source.edition().get('rating_repair', {}).values()):
            raise ValueError('rating-history-source-still-published')
        return {'phase': 'rollback_source', 'restore_source_sha256': original['prestate']['source_sha256'],
            'prestate': {'pointer': pointer, 'pointer_sha256': file_digest(source.root/'CURRENT.json'), 'source_sha256': source_hash}}

    def build(self, request, operation_id):
        runtime, source, _, _, _, _ = self.targets(request, operation_id)
        if request['phase'].startswith('rollback_'):
            return self.rollback_plan(request, runtime, source)
        raw, document, dates = self.material(request, operation_id, runtime)
        installed = rating_star_history_path(runtime)
        authority = {k: request[k] for k in ('runtime_sha', 'storage_manifest_sha256', 'runtime_contract_sha256', 'source_sha256')}
        if request['phase'] == 'install_source':
            if installed.is_symlink():
                raise ValueError('rating-history-source-path-invalid')
            prior = file_digest(installed) if installed.exists() else None
            if prior is not None and prior != request['source_sha256']:
                raise ValueError('rating-history-source-already-installed-different')
            validation = plan_repair(source, document=document, source_sha256=request['source_sha256'],
                expected_base=source._current()['current'], dates=dates, operation_id=operation_id,
                authority=authority, deadline=time.monotonic()+BUDGET_SECONDS)
            return {'phase': 'install_source', 'target': str(installed), 'source_sha256': request['source_sha256'],
                    'prestate': {**authority, 'source_sha256': prior, 'history_edition_id': validation['claim']['base_edition_id'],
                                 'history_pointer_sha256': validation['claim']['base_pointer_sha256']},
                    'roster_preflight_sha256': digest(validation), 'dates': dates}
        return plan_repair(source, document=document, source_sha256=request['source_sha256'],
            expected_base=request['expected_base_edition'], dates=dates, operation_id=operation_id,
            authority=authority, deadline=time.monotonic()+BUDGET_SECONDS)

    def preview(self, request, operation_id):
        runtime, source, _, journal, _, _ = self.targets(request, operation_id)
        if journal.exists():
            saved = json.loads(journal.read_bytes())
            if saved['request_sha256'] != digest(request):
                raise ValueError('rating-history-operation-request-changed')
            plan = saved['plan']
        else:
            plan = self.build(request, operation_id)
        if request['phase'].startswith('rollback_'):
            return {'operation_id': operation_id, 'target': str(source.root),
                'scope': {'phase': request['phase'], 'original_operation_id': request['original_operation_id']},
                'prestate_sha256': digest(plan['prestate']), 'candidate_sha256': digest(plan), 'candidate': plan,
                'recovery': {'kind': 'retained-original-and-repaired-objects', 'path': str(journal)}}
        install = request['phase'] == 'install_source'
        return {'operation_id': operation_id, 'target': str(rating_star_history_path(runtime) if install else source.root),
            'scope': {'phase': request['phase'], 'dates': plan['dates'] if install else sorted(plan['patches']),
                      'changed_cells': 0 if install else plan['changed_cells'], 'cells_per_day': 0 if install else 8},
            'prestate_sha256': digest(plan['prestate']) if install else 'sha256:'+plan['claim']['base_pointer_sha256'],
            'candidate_sha256': digest(plan), 'candidate': plan,
            'recovery': {'kind': 'immutable-source-exclusive-install' if install else 'durably-pinned-base-edition',
                         'path': str(journal), **({} if install else {'base_edition_id': plan['claim']['base_edition_id']})}}

    @contextmanager
    def admission(self, request, runtime):
        from apps.business_data_maintenance import _ExclusiveRestoreLock
        from packages.application.business_data_write_barrier import _BarrierLock
        from packages.application.business_data_procedure_admission import AdmissionLease, admission_idle
        from packages.application.business_data_heavy_admission import heavy_admitted
        with _ExclusiveRestoreLock(runtime), _BarrierLock(runtime):
            binding = _held_binding(runtime, request)
            activity = admission_idle(runtime)
            if not activity['ready'] or not activity['idle']:
                raise ValueError('rating-history-admission-not-idle')
            token = _HELD_RATING.set((os.getpid(), runtime.resolve(), request, binding))
            try:
                lease = AdmissionLease.held_rating_history(runtime)
                try:
                    if lease.fd is None:
                        raise ValueError('rating-history-admission-missing')
                    with lease.entered(), heavy_admitted(runtime, operation='rating_history'), finished_builder_slot(runtime) as state:
                        if state != 'idle':
                            raise ValueError('rating-history-builder-not-idle')
                        yield
                finally:
                    lease.close()
            finally:
                _HELD_RATING.reset(token)
                if _held_binding(runtime, request) != binding:
                    raise ValueError('rating-history-held-window-changed')

    def apply(self, request, operation_id, preview):
        runtime, source, candidate, journal, contract_path, contract = self.targets(request, operation_id)
        try:
            with self.admission(request, runtime):
                runtime_storage_admission(source.root.parent, contract_path, contract['formula_epoch'])
                if journal.exists():
                    raise ValueError('rating-history-already-submitted-readback-only')
                plan = self.build(request, operation_id)
                if digest(plan) != preview['candidate_sha256']:
                    raise ValueError('rating-history-candidate-cas-drift')
                journal.parent.mkdir(mode=0o700, exist_ok=True)
                durable_json(journal, {'request_sha256': digest(request), 'plan': plan})
                def revalidate():
                    require_held_rating_history(runtime)
                    self.targets(request, operation_id)
                    if not request['phase'].startswith('rollback_'):
                        self.material(request, operation_id, runtime)
                    return True
                revalidate()
                if request['phase'].startswith('rollback_'):
                    with source._writer():
                        if self.rollback_plan(request, runtime, source) != plan:
                            raise ValueError('rating-history-rollback-cas-drift')
                        if request['phase'] == 'rollback_history':
                            _atomic(source.root/'CURRENT.json', {'current': plan['restore_edition'], 'previous': plan['prestate']['pointer']['current']})
                        elif plan['restore_source_sha256'] is None:
                            rating_star_history_path(runtime).unlink()
                            descriptor = os.open(runtime, os.O_RDONLY)
                            try:
                                os.fsync(descriptor)
                            finally:
                                os.close(descriptor)
                elif request['phase'] == 'install_source':
                    raw, _, _ = self.material(request, operation_id, runtime)
                    with source._writer():
                        if file_digest(source.root/'CURRENT.json') != 'sha256:'+plan['prestate']['history_pointer_sha256']:
                            raise ValueError('rating-history-source-install-baseline-drift')
                        immutable_install(rating_star_history_path(runtime), raw)
                else:
                    publish_repair(source, candidate, plan, revalidate=revalidate, deadline=time.monotonic()+BUDGET_SECONDS)
            return {'operation_id': operation_id, 'disposition': 'submitted'}
        except Exception:
            if journal.exists():
                raise AmbiguousSubmit('rating-history-requires-readback') from None
            raise

    def readback(self, request, operation_id):
        runtime, source, _, journal, _, _ = self.targets(request, operation_id)
        if not journal.exists():
            return {'operation_id': operation_id, 'state': 'not_submitted'}
        saved = json.loads(journal.read_bytes())
        if saved['request_sha256'] != digest(request):
            raise ValueError('rating-history-operation-request-changed')
        try:
            if request['phase'].startswith('rollback_'):
                plan = saved['plan']
                installed = rating_star_history_path(runtime)
                if request['phase'] == 'rollback_source':
                    actual = file_digest(installed) if installed.exists() else None
                    if actual != plan['restore_source_sha256'] or file_digest(source.root/'CURRENT.json') != plan['prestate']['pointer_sha256']:
                        raise ValueError('rating-history-source-rollback-unproven')
                else:
                    if source._current() != {'current': plan['restore_edition'], 'previous': plan['prestate']['pointer']['current']}:
                        raise ValueError('rating-history-rollback-unproven')
                    from packages.application.rating_star_history_repair import verify_base
                    verify_base(source, plan['original'], deadline=time.monotonic()+BUDGET_SECONDS)
                return {'operation_id': operation_id, 'state': 'applied', 'phase': request['phase']}
            installed = rating_star_history_path(runtime)
            if installed.is_symlink() or file_digest(installed) != request['source_sha256']:
                raise ValueError('rating-history-installed-source-drift')
            load_rating_star_history(installed)
            if request['phase'] == 'repair_history':
                pointer = source._current()
                verify_retained(source, saved['plan'], source.edition(pointer['current']), deadline=time.monotonic()+BUDGET_SECONDS)
                if source._current() != pointer:
                    raise ValueError('rating-history-readback-pointer-changed')
        except Exception:
            return {'operation_id': operation_id, 'state': 'ambiguous', 'reason': 'rating-history-publication-not-proven'}
        return {'operation_id': operation_id, 'state': 'applied', 'source_sha256': request['source_sha256'],
                **({'edition_id': pointer['current']} if request['phase'] == 'repair_history' else {})}
