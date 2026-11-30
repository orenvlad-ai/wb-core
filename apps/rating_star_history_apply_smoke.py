"""Rating archive scope, copy-CAS, durable pins, and one-submit installation."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import date, timedelta
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.production_apply_launcher import execute
from apps.production_apply_contract import AmbiguousSubmit
from apps.rating_star_history_apply import RatingStarHistoryAdapter, immutable_install, digest as request_digest
from apps.web_vitrina_history_store_smoke import setup_units, vector_for, expect_error
from apps.web_vitrina_history_group_repair_smoke import object_rows
from packages.application.rating_star_history import rating_history_cell, load_rating_star_history
from packages.application.rating_star_history_repair import GROUPS, plan_repair, publish_repair, verify_candidate, verify_retained, repaired_edition
from packages.application.web_vitrina_history_compiler import digest
from packages.application.web_vitrina_history_store import HistoryStore, HistoryUnavailable, _atomic
from packages.application.business_data_procedure_admission import AdmissionLease

DAYS = ['2026-10-05', '2026-10-06']


def fixture(root):
    catalog, samples = setup_units()
    sample = next(iter(samples.values()))
    units = {d: {**deepcopy(sample), 'date': d} for d in DAYS}
    groups = {}
    for i, g in enumerate(sorted(GROUPS)):
        groups[g] = {'nm_ids': [100+i], 'stars': [0, 0, 0, 0, i]}
        for scope, metric in [('GROUP:'+g, 'avg_card_rating'), ('SKU:'+str(100+i), 'card_rating')]:
            rid = scope+'|'+metric
            row = deepcopy(catalog['rows']['TOTAL|stock'])
            row.update(row_id=rid, group_id='group:'+g, row_kind='sku' if scope.startswith('SKU:') else 'group')
            catalog['rows'][rid] = row
            catalog['order'].append(rid)
            for unit in units.values():
                unit['cells'][rid] = deepcopy(unit['cells']['TOTAL|stock'])
                unit['members'].append(rid)
    rid = 'TOTAL|avg_card_rating'
    catalog['rows'][rid] = {**deepcopy(catalog['rows']['TOTAL|stock']), 'row_id': rid}
    catalog['order'].append(rid)
    for unit in units.values():
        unit['cells'][rid] = deepcopy(unit['cells']['TOTAL|stock'])
        unit['members'].append(rid)
    observed = '2026-11-28T12:00:00+00:00'
    cells = [rating_history_cell(DAYS[0], observed, s) for s in ([0]*5, [0,0,0,0,3])]
    catalog['presentation'] = {'formatters': [], 'renderers': [{'renderer_id': c[4], 'formatter_id': c[3]} for c in cells]}
    source = HistoryStore(root/'source', max_store_bytes=64*1024**2)
    vector = vector_for(units)
    result = source.update(vector=vector, catalog=catalog, compile_day=lambda d: deepcopy(units[d]), revalidate=lambda: vector)
    document = {'contract': 'rating_star_history_v1', 'days': {d: {
        'report_end': (date.fromisoformat(d)-timedelta(days=1)).isoformat(), 'observed_at': observed,
        'groups': deepcopy(groups), 'account_stars': [0,0,0,0,21]} for d in DAYS}}
    return source, result['edition_id'], document, catalog, units


def plan(source, base, document, operation='rating-fixture'):
    return plan_repair(source, expected_base=base, document=document,
        source_sha256='sha256:'+digest(document), dates=DAYS, operation_id=operation, authority={'fixture': True})


@contextmanager
def admitted(*args):
    yield


def main():
    with tempfile.TemporaryDirectory(prefix='rating-history-test-') as raw:
        root = Path(raw).resolve()
        source, base, document, catalog, units = fixture(root)
        invalid_input = root/'unregistered-history.json'
        invalid_input.write_text(json.dumps({**document, 'contract': 'unregistered_history_v0'}))
        expect_error(lambda: load_rating_star_history(invalid_input), ValueError, 'invalid rating history contract')
        original = deepcopy(source.edition())
        originals = {d: object_rows(source, r) for d,r in original['days'].items()}
        files = {str(p): p.read_bytes() for p in source.root.rglob('*') if p.is_file()}
        prepared = plan(source, base, document)
        assert files == {str(p): p.read_bytes() for p in source.root.rglob('*') if p.is_file()}
        assert prepared['changed_cells'] == 16
        patches = prepared['patches'][DAYS[0]]
        assert len(patches) == 8 and patches['TOTAL|avg_card_rating'][0] == 5
        zero_group = sorted(GROUPS)[0]
        assert patches['GROUP:'+zero_group+'|avg_card_rating'][0] in ('', None)
        bad = deepcopy(document)
        bad['days'][DAYS[0]]['groups'][zero_group]['nm_ids'] = [999]
        expect_error(lambda: plan(source, base, bad), HistoryUnavailable, 'roster_drift')
        bad = deepcopy(document)
        bad['days'][DAYS[0]]['account_stars'][4] += 1
        expect_error(lambda: plan(source, base, bad), HistoryUnavailable, 'reconciliation')
        expect_error(lambda: plan_repair(source, expected_base=base, document=document,
            source_sha256='fixture', dates=DAYS[::-1], operation_id='bad', authority={}), (HistoryUnavailable, ValueError))
        candidate = HistoryStore(root/'candidate', max_store_bytes=64*1024**2)
        published = publish_repair(source, candidate, prepared, revalidate=lambda: True)
        after = source.edition(published)
        verify_retained(source, prepared, after)
        assert source._current()['previous'] == base
        assert after['consumed'] == original['consumed'] and after['catalog'] == original['catalog']
        assert 'source_repair' not in after and 'group_repair' not in after
        for d, ref in after['days'].items():
            blobs, metadata = object_rows(source, ref)
            old_blobs, old_metadata = originals[d]
            assert metadata == old_metadata
            assert all(blob == old_blobs[r] for r,blob in blobs.items() if r not in prepared['patches'][d])
        expect_error(lambda: publish_repair(source, candidate, prepared, revalidate=lambda: True), HistoryUnavailable, 'superseded')
        tampered = deepcopy(prepared)
        tampered['patches'][DAYS[0]]['TOTAL|stock'] = patches['TOTAL|avg_card_rating']
        tampered['claim']['patches_sha256'] = digest(tampered['patches'])
        tampered['claim']['allowlisted_row_ids'] = {d: sorted(p) for d,p in tampered['patches'].items()}
        expect_error(lambda: verify_candidate(source, source, tampered, after), HistoryUnavailable, 'patch_proof_changed')
        # GC retains the actual pre-deployment baseline independently of TTL.
        source._collect(pin_ttl_seconds=-1)
        assert source.edition(base) == original
        for d,ref in original['days'].items():
            assert object_rows(source, ref) == originals[d]
        # A normal rolling cycle keeps exact archived objects and claims. No
        # explicit archive backfill, fake epoch, or scheduled re-trigger is used.
        vector = {'coverage': 'complete_frozen_native_v1', 'epoch': 'new-native-epoch',
                  'dates': {d: digest([d, 'fresh']) for d in DAYS}}
        refreshed = source.update(vector=vector, catalog=catalog, compile_day=lambda d: deepcopy(units[d]),
            revalidate=lambda: vector, business_date='2026-10-19')
        assert refreshed['status'] == 'published'
        current = source.edition()
        assert current['days'][DAYS[0]] == after['days'][DAYS[0]]
        assert current['rating_repair'] == {DAYS[0]: after['rating_repair'][DAYS[0]]}
        assert DAYS[1] not in current.get('rating_repair', {})

        runtime = root/'runtime'
        (runtime/'evidence').mkdir(parents=True)
        installed = runtime/'rating_star_history_v1.json'
        immutable_install(installed, b'first')
        immutable_install(installed, b'first')
        expect_error(lambda: immutable_install(installed, b'second'), ValueError, 'already-installed-different')
        assert installed.read_bytes() == b'first'
        installed.unlink()
        operation = 'rating-install-test'
        staged = runtime/'evidence'/(operation+'.rating-star-history.input.json')
        staged.write_text(json.dumps(document))
        os.chmod(staged, 0o600)
        request = {'phase': 'install_source', 'source_path': str(staged),
            'source_sha256': 'sha256:'+hashlib.sha256(staged.read_bytes()).hexdigest(),
            'date_from': DAYS[0], 'date_to': DAYS[-1], 'runtime_sha': 'a'*40,
            'storage_manifest_sha256': 'sha256:'+'b'*64, 'runtime_contract_sha256': 'sha256:'+'c'*64}
        adapter = RatingStarHistoryAdapter()
        journal = runtime/'evidence'/(operation+'.rating-history-before.json')
        targets = (runtime, source, candidate, journal, root/'contract.json', {'formula_epoch': 'fixture'})
        with patch.object(adapter, 'targets', return_value=targets), patch.object(adapter, 'admission', admitted), \
                patch('apps.rating_star_history_apply.runtime_storage_admission'), patch('apps.rating_star_history_apply.require_held_rating_history'):
            preview = adapter.preview(request, operation)
            assert not journal.exists() and not installed.exists()
            adapter.apply(request, operation, preview)
            assert adapter.readback(request, operation)['state'] == 'applied'
            expect_error(lambda: adapter.apply(request, operation, preview), AmbiguousSubmit)
            receipt = execute(action='apply', adapter_name='fixture', operation_id=operation, request=request,
                expected_prestate=preview['prestate_sha256'], expected_candidate=preview['candidate_sha256'], adapters={'fixture': adapter})
            assert receipt['state'] == 'applied' and receipt.get('submit') is None
            installed.chmod(0o600)
            installed.write_bytes(b'corrupt')
            assert adapter.readback(request, operation)['state'] == 'ambiguous'
            expect_error(lambda: execute(action='apply', adapter_name='fixture', operation_id=operation, request=request,
                expected_prestate=preview['prestate_sha256'], expected_candidate=preview['candidate_sha256'], adapters={'fixture': adapter}), Exception, 'operation-not-ready')
        # Full registered-adapter sequence including explicit, separately
        # journaled rollback. The actual original baseline is restored by CAS.
        source2, base2, document2, _, _ = fixture(root/'adapter-fixture')
        runtime2 = root/'adapter-runtime'
        (runtime2/'evidence').mkdir(parents=True)
        candidate2 = HistoryStore(root/'adapter-candidate')
        staged2 = runtime2/'evidence/rating-install.rating-star-history.input.json'
        staged2.write_text(json.dumps(document2)); staged2.chmod(0o600)
        forward = {**request, 'source_path': str(staged2), 'source_sha256': 'sha256:'+hashlib.sha256(staged2.read_bytes()).hexdigest()}
        def selected(req, op):
            return (runtime2, source2, candidate2, runtime2/'evidence'/(op+'.rating-history-before.json'), root/'contract.json', {'formula_epoch': 'fixture'})
        with patch.object(adapter, 'targets', side_effect=selected), patch.object(adapter, 'admission', admitted), \
                patch('apps.rating_star_history_apply.runtime_storage_admission'), patch('apps.rating_star_history_apply.require_held_rating_history'):
            def submit(req, op):
                pre = adapter.preview(req, op)
                return execute(action='apply', adapter_name='fixture', operation_id=op, request=req,
                    expected_prestate=pre['prestate_sha256'], expected_candidate=pre['candidate_sha256'], adapters={'fixture': adapter})
            assert submit(forward, 'rating-install')['state'] == 'applied'
            repair = {**forward, 'phase': 'repair_history', 'expected_base_edition': base2}
            assert submit(repair, 'rating-repair')['state'] == 'applied'
            repaired = source2._current()['current']
            assert repaired != base2
            history_rollback = {**forward, 'phase': 'rollback_history', 'original_operation_id': 'rating-repair',
                'original_request_sha256': request_digest(repair), 'expected_repaired_edition': repaired}
            source_rollback = {**forward, 'phase': 'rollback_source', 'original_operation_id': 'rating-install',
                'original_request_sha256': request_digest(forward), 'expected_base_edition': base2,
                'repair_operation_id': 'rating-repair', 'repair_request_sha256': request_digest(repair)}
            expect_error(lambda: adapter.preview(source_rollback, 'rating-source-rollback'), ValueError, 'baseline-drift')
            # A later publication with unchanged rating objects is still not
            # permission to roll back its unrelated metadata or days.
            later = {**source2.edition(), 'unrelated_later_publication': True}
            later_id = digest(later)
            _atomic(source2.root/'editions'/(later_id+'.json'), later)
            _atomic(source2.root/'CURRENT.json', {'current': later_id, 'previous': base2})
            expect_error(lambda: adapter.preview({**history_rollback, 'expected_repaired_edition': later_id},
                'rating-history-rollback'), ValueError, 'later-publication')
            _atomic(source2.root/'CURRENT.json', {'current': repaired, 'previous': base2})
            assert submit(history_rollback, 'rating-history-rollback')['state'] == 'applied'
            assert source2._current()['current'] == base2
            assert adapter.readback(repair, 'rating-repair')['state'] == 'ambiguous'
            assert submit(source_rollback, 'rating-source-rollback')['state'] == 'applied'
            assert not (runtime2/'rating_star_history_v1.json').exists()
            assert submit(source_rollback, 'rating-source-rollback')['state'] == 'applied'
        expect_error(lambda: AdmissionLease.held_rating_history(runtime), ValueError, 'held-owner-required')
        expect_error(lambda: execute(action='preview', adapter_name='unregistered_rating_history_override',
            operation_id='invalid-adapter', request={}), Exception, 'adapter-not-registered')
        print('rating_star_history_apply_smoke: ok')


if __name__ == '__main__':
    main()
