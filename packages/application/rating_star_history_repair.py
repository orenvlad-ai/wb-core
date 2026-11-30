"""Exact TOTAL/GROUP rating overlays on dated immutable history objects.

No SKU cells, native proof, roster, catalog, or consumed watermark is rebuilt.
The native copy/verify/CAS primitives and durable base pins retain rollback data.
"""
from copy import deepcopy
import hashlib
import os
import uuid

from packages.application.rating_star_history import rating_history_cell
from packages.application.web_vitrina_history_compiler import digest, dates_between
from packages.application.web_vitrina_history_store import HistoryUnavailable, _atomic, _json, _directory_fd, source_repair_pins
from packages.application.web_vitrina_history_group_repair import (
    _catalog, _unit, _patched_object, _copy, _same_file, _separate, _deadline,
)
from packages.application.web_vitrina_source_history_repair import pin_base
from packages.application.web_vitrina_view_model import _FORMATTER_LIBRARY

CONTRACT = 'dated_rating_star_history_repair_v1'
GROUPS = frozenset(('clean', 'matte', 'anti_spy', 'no_frame_clean', 'no_frame_matte', 'no_frame_anti_spy', 'other'))
METRIC = 'avg_card_rating'


def project_day(day, material, unit, catalog, presentation_catalog):
    for structural in (catalog, presentation_catalog):
        if (len(structural['order']) != len(set(structural['order']))
                or set(structural['order']) != set(structural['rows'])):
            raise HistoryUnavailable('rating_history_catalog_order_invalid')
    groups = {g: set() for g in GROUPS}
    membership = unit['members']
    if len(membership) != len(set(membership)):
        raise HistoryUnavailable('rating_history_duplicate_members')
    for row in membership:
        if not row.startswith('SKU:'):
            continue
        nm_id = int(row.split('|')[0][4:])
        group = catalog['rows'][row].get('group_id', '')
        if not group.startswith('group:') or group[6:] not in GROUPS:
            raise HistoryUnavailable('rating_history_group_unknown')
        groups[group[6:]].add(nm_id)
    actual = {g: sorted(n) for g, n in groups.items()}
    if (set(material['groups']) != GROUPS
            or actual != {g: item['nm_ids'] for g, item in material['groups'].items()}):
        raise HistoryUnavailable('rating_history_dated_roster_drift')
    all_ids = [nm for ids in actual.values() for nm in ids]
    if len(all_ids) != len(set(all_ids)):
        raise HistoryUnavailable('rating_history_multiple_group_membership')
    stars = [sum(material['groups'][g]['stars'][i] for g in GROUPS) for i in range(5)]
    if stars != material['account_stars']:
        raise HistoryUnavailable('rating_history_account_reconciliation')
    patch = {'TOTAL|'+METRIC: rating_history_cell(day, material['observed_at'], stars)}
    for group in sorted(GROUPS):
        patch['GROUP:'+group+'|'+METRIC] = rating_history_cell(day, material['observed_at'], material['groups'][group]['stars'])
    if not set(patch) <= set(unit['cells']) or not set(patch) <= set(membership):
        raise HistoryUnavailable('rating_history_required_cell_absent')
    assets = presentation_catalog.get('presentation', {})
    renderers = {r['renderer_id']: r.get('formatter_id') for r in assets.get('renderers', [])}
    formatters = {f['formatter_id'] for f in assets.get('formatters', [])} | _FORMATTER_LIBRARY.keys()
    if any(len(c) != 16 or renderers.get(c[4]) != c[3] or c[3] not in formatters for c in patch.values()):
        raise HistoryUnavailable('rating_history_presentation_asset_missing')
    return patch


def plan_repair(source, *, document, source_sha256, expected_base, dates, operation_id, authority, deadline=None):
    if (not dates or dates != dates_between('2026-10-05', dates[-1])
            or dates != sorted(document['days']) or len(dates) > source.max_days):
        raise HistoryUnavailable('rating_history_date_scope_invalid')
    pointer = (source.root/'CURRENT.json').read_bytes()
    if (source._current() or {}).get('current') != expected_base:
        raise HistoryUnavailable('rating_history_superseded')
    old = source.edition(expected_base)
    if not set(dates) <= set(old['days']):
        raise HistoryUnavailable('rating_history_unpublished_date')
    patches, refs, cache, changed = {}, {}, {}, 0
    serving = _catalog(source, old['catalog'], deadline, cache)
    for day in dates:
        _deadline(deadline)
        catalog = _catalog(source, source.day_catalogs(old)[day], deadline, cache)
        ref = old['days'][day]
        unit, _, _ = _unit(source, source.root/'objects'/(ref+'.sqlite3'), ref, day, catalog, deadline)
        patch = project_day(day, document['days'][day], unit, catalog, serving)
        patches[day], refs[day] = patch, ref
        changed += sum(unit['cells'][r] != c for r, c in patch.items())
    claim = {'contract': CONTRACT, 'operation_id': operation_id, 'base_edition_id': expected_base,
        'base_pointer_sha256': hashlib.sha256(pointer).hexdigest(), 'base_objects': refs,
        'source_sha256': source_sha256, 'authority': deepcopy(authority),
        'patches_sha256': digest(patches), 'allowlisted_row_ids': {d: sorted(p) for d,p in patches.items()},
        'presentation_catalog_id': old['catalog'], 'native_proofs_retained': True,
        'fresh_native_watermark_claimed': False}
    if (source.root/'CURRENT.json').read_bytes() != pointer:
        raise HistoryUnavailable('rating_history_superseded')
    return {'claim': claim, 'patches': patches, 'changed_cells': changed}


def retained_claim(claim, day, ref):
    return {'contract': CONTRACT, 'operation_id': claim['operation_id'], 'claim_sha256': digest(claim),
        'source_sha256': claim['source_sha256'], 'object_id': ref,
        'base_edition_id': claim['base_edition_id'], 'base_object': claim['base_objects'][day]}


def repaired_edition(old, refs, claim):
    edition = {**deepcopy(old), 'days': dict(refs)}
    # Whole-object certificates cannot survive an object replacement. Do not
    # relabel prior source/group repairs as this rating-only correction.
    for key in ('source_repair', 'rating_repair'):
        retained = {d: c for d,c in edition.get(key, {}).items() if refs.get(d) == c.get('object_id')}
        edition.pop(key, None)
        if retained:
            edition[key] = retained
    if 'group_repair' in old:
        retained = old.get('group_repair_retained_days')
        if retained is None:
            retained = {d: old['days'][d] for d,base in old['group_repair']['base_objects'].items()
                        if d in old['days'] and old['days'][d] != base}
        retained = {d: r for d,r in retained.items() if refs.get(d) == r}
        edition.pop('group_repair', None)
        edition.pop('group_repair_retained_days', None)
        if retained:
            edition['group_repair'] = deepcopy(old['group_repair'])
            edition['group_repair_retained_days'] = retained
    edition.setdefault('rating_repair', {}).update({d: retained_claim(claim, d, refs[d]) for d in claim['base_objects']})
    return edition


def verify_candidate(source, candidate, plan, edition, *, deadline=None):
    claim = plan['claim']
    old = source.edition(claim['base_edition_id'])
    if (claim['contract'] != CONTRACT or claim['patches_sha256'] != digest(plan['patches'])
            or claim['presentation_catalog_id'] != old['catalog']
            or claim['allowlisted_row_ids'] != {d: sorted(p) for d,p in plan['patches'].items()}
            or claim['base_objects'] != {d: old['days'][d] for d in plan['patches']}
            or any(set(p) != {'TOTAL|'+METRIC, *('GROUP:'+g+'|'+METRIC for g in GROUPS)} for p in plan['patches'].values())):
        raise HistoryUnavailable('rating_history_patch_proof_changed')
    if set(edition['days']) != set(old['days']) or edition != repaired_edition(old, edition['days'], claim):
        raise HistoryUnavailable('rating_history_metadata_changed')
    cache = {}
    for day, old_id in old['days'].items():
        _deadline(deadline)
        if day not in plan['patches']:
            if edition['days'][day] != old_id:
                raise HistoryUnavailable('rating_history_outside_scope')
            continue
        catalog = _catalog(source, source.day_catalogs(old)[day], deadline, cache)
        before, blobs, metadata = _unit(source, source.root/'objects'/(old_id+'.sqlite3'), old_id, day, catalog, deadline)
        new_id = edition['days'][day]
        owner = source if new_id == old_id else candidate
        after, new_blobs, new_metadata = _unit(owner, owner.root/'objects'/(new_id+'.sqlite3'), new_id, day, catalog, deadline)
        patch = plan['patches'][day]
        if (metadata != new_metadata or set(blobs) != set(new_blobs)
                or after['cells'] != {**before['cells'], **patch}
                or any(blobs[r] != new_blobs[r] for r in blobs if r not in patch)):
            raise HistoryUnavailable('rating_history_non_target_changed')


def verify_retained(source, plan, current, *, deadline=None):
    claim = plan['claim']
    if source_repair_pins(source.root).get(claim['operation_id']) != {
            'base_edition_id': claim['base_edition_id'], 'claim_sha256': digest(claim)}:
        raise HistoryUnavailable('rating_history_pin_unproven')
    old = source.edition(claim['base_edition_id'])
    refs = dict(old['days'])
    for day in plan['patches']:
        ref = current['days'].get(day)
        if (current.get('rating_repair', {}).get(day) != retained_claim(claim, day, ref)
                or source.day_catalogs(current).get(day) != source.day_catalogs(old)[day]):
            raise HistoryUnavailable('rating_history_retained_claim_changed')
        refs[day] = ref
    verify_candidate(source, source, plan, repaired_edition(old, refs, claim), deadline=deadline)


def publish_repair(source, candidate, plan, *, revalidate, deadline=None):
    _separate(source, candidate)
    claim = plan['claim']
    with candidate._writer(), source._writer():
        if hashlib.sha256((source.root/'CURRENT.json').read_bytes()).hexdigest() != claim['base_pointer_sha256'] or not revalidate():
            raise HistoryUnavailable('rating_history_superseded')
        old = source.edition(claim['base_edition_id'])
        refs, cache = dict(old['days']), {}
        for day, patch in plan['patches'].items():
            catalog = _catalog(source, source.day_catalogs(old)[day], deadline, cache)
            unit, _, _ = _unit(source, source.root/'objects'/(refs[day]+'.sqlite3'), refs[day], day, catalog, deadline)
            refs[day] = _patched_object(source, candidate, refs[day], unit, patch, deadline)
        edition = repaired_edition(old, refs, claim)
        verify_candidate(source, candidate, plan, edition, deadline=deadline)
        pin_base(source, claim)
        edition_id = digest(edition)
        candidate._reserve(len(_json(edition))+4096)
        _atomic(candidate.root/'editions'/(edition_id+'.json'), edition)
        paths = [('objects', ref+'.sqlite3') for d,ref in refs.items() if ref != old['days'][d]]
        paths.append(('editions', edition_id+'.json'))
        for folder, name in dict.fromkeys(paths):
            _deadline(deadline)
            src, dst = candidate.root/folder/name, source.root/folder/name
            if dst.exists():
                if not _same_file(src, dst, deadline):
                    raise HistoryUnavailable('rating_history_object_conflict')
                continue
            temporary = dst.with_name('.building-'+uuid.uuid4().hex)
            try:
                _copy(src, temporary, source, deadline)
                temporary.replace(dst)
                with _directory_fd(dst.parent) as fd:
                    os.fsync(fd)
            finally:
                temporary.unlink(missing_ok=True)
        _deadline(deadline)
        if not revalidate() or hashlib.sha256((source.root/'CURRENT.json').read_bytes()).hexdigest() != claim['base_pointer_sha256']:
            raise HistoryUnavailable('rating_history_superseded')
        source._reserve(4096)
        _atomic(source.root/'CURRENT.json', {'current': edition_id, 'previous': claim['base_edition_id']})
        return edition_id


def verify_base(source, plan, *, deadline=None):
    """Read actual pinned before-image objects after an explicit rollback."""
    claim = plan['claim']
    old = source.edition(claim['base_edition_id'])
    if source_repair_pins(source.root).get(claim['operation_id']) != {
            'base_edition_id': claim['base_edition_id'], 'claim_sha256': digest(claim)}:
        raise HistoryUnavailable('rating_history_pin_unproven')
    cache = {}
    for day, ref in claim['base_objects'].items():
        if old['days'].get(day) != ref:
            raise HistoryUnavailable('rating_history_base_changed')
        catalog = _catalog(source, source.day_catalogs(old)[day], deadline, cache)
        _unit(source, source.root/'objects'/(ref+'.sqlite3'), ref, day, catalog, deadline)
