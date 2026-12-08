"""Reserve space on the volumes that actually host cleaner work and recovery."""
from __future__ import annotations

from contextlib import closing, contextmanager
from pathlib import Path
import shutil
import sqlite3

from packages.contracts.search_cluster_cleaner import CleanerError

SAFETY_BYTES = 64 * 1024 * 1024


def file_bytes(path):
    path = Path(path)
    total = 0
    for p in (path, *(Path(str(path) + suffix) for suffix in ('-wal', '-shm', '-journal'))):
        try:
            total += p.stat().st_size
        except FileNotFoundError:
            pass
    return total


@contextmanager
def _snapshot(path):
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        yield db


def _reserve(path, runtime):
    from packages.application import root_storage_policy as policy
    hosted = Path('/opt/wb-core-runtime/state')
    if not runtime.is_relative_to(hosted) and not policy._hosted_runtime_marker_present():
        return 0
    rules = policy.load_policy()
    volumes = rules['storage_registry']['filesystems']
    if path.is_relative_to(Path(volumes['backup']['path'])):
        raise CleanerError('audit_storage_budget', 'Резервный том не является рабочей БД чистки', 423)
    role = 'generation' if path.is_relative_to(Path(volumes['generation']['path'])) else 'root'
    contract = volumes[role]
    try:
        policy._assert_filesystem_identity(path, role=role, contract=contract)
    except (OSError, RuntimeError) as exc:
        raise CleanerError('audit_storage_budget', 'Не подтверждена файловая система чистки', 423) from exc
    return int(contract['reserve_bytes'])


def _volumes(runtime, operational, local_bytes, receiver_bytes, *, local_only=False):
    volumes = {}
    paths = [(runtime, local_bytes)]
    if not local_only:
        paths.append((operational.parent, receiver_bytes))
    for path, amount in paths:
        dev = path.stat().st_dev
        if local_only:
            from packages.application.root_storage_policy import NORMAL_AVAILABLE_BYTES
            floor = NORMAL_AVAILABLE_BYTES if runtime.is_relative_to(Path('/opt/wb-core-runtime/state')) else 0
        else:
            floor = _reserve(path, runtime)
        free = shutil.disk_usage(path).free
        volume = volumes.setdefault(dev, dict(device=dev, paths=[], free_bytes=free, work_bytes=0, floor_bytes=0))
        volume['paths'].append(str(path))
        volume['free_bytes'] = min(volume['free_bytes'], free)
        volume['work_bytes'] += amount
        volume['floor_bytes'] = max(volume['floor_bytes'], floor)
    for volume in volumes.values():
        volume['required_bytes'] = volume['work_bytes'] + volume['floor_bytes'] + SAFETY_BYTES
        volume['sufficient'] = volume['free_bytes'] >= volume['required_bytes']
    return list(volumes.values())


def storage_budget(store, *, incoming_bytes=0, item_count=0, migration=False,
                   phase=None, shadow_path=None, receiver=None, changed=None, restore_inline=False):
    from packages.application.search_cluster_cleaner_audit_transport import local_authority
    from packages.application.search_cluster_cleaner_migration_size import ObjectSizes, source_footprint
    from packages.application.search_cluster_cleaner_migration import _legacy_restore_measure

    runtime = store.registry.runtime_dir.resolve()
    path = store.path.resolve()
    dedicated = store.separated
    authority = None
    backlog = reservations = local_expansion = local_refs = admin_outbox_bytes = 0
    if dedicated:
        with (_snapshot(path) if migration else store.read()) as c:
            authority = local_authority(c)
            cursor = (authority['committed_sequence'] if authority else
                      c.execute('SELECT acknowledged FROM cleaner_audit_source').fetchone()[0])
            backlog = c.execute('SELECT coalesce(sum(length(CAST(payload AS BLOB))),0) '
                                'FROM cleaner_audit_outbox WHERE sequence>?', (cursor,)).fetchone()[0]
            if c.execute("SELECT 1 FROM sqlite_master WHERE name='cleaner_audit_reservations'").fetchone():
                reservations = c.execute('SELECT coalesce(sum(reserved_bytes),0) '
                                         'FROM cleaner_audit_reservations WHERE released=0').fetchone()[0]
            if migration:
                local_expansion, local_refs = _legacy_restore_measure(c)
                # An administrative export can replay from sequence zero after
                # a receiver restore, including already accepted local events.
                admin_outbox_bytes = c.execute(
                    'SELECT coalesce(sum(length(CAST(payload AS BLOB))),0) FROM cleaner_audit_outbox'
                ).fetchone()[0]
    staging = runtime / 'cleaner-audit-staging'
    stage_bytes = sum(p.stat().st_size for p in staging.glob('*') if p.is_file())
    incoming = max(0, int(incoming_bytes)) * 6 + max(0, int(item_count)) * 16384
    phase = phase or ('rollback' if dedicated and migration else 'shadow' if migration else 'admission')
    footprint = {}
    common_expansion = common_refs = 0
    local_only = bool(authority) and not migration and phase != 'handoff'
    operational = None if local_only else store.registry.resolve('operational').resolve()
    if migration:
        def measure(db):
            from packages.application.search_cluster_cleaner_migration import _changed_tables
            result = source_footprint(db, seed=not dedicated)
            # A fresh shadow copies the receiver's exact cleaner tables. With
            # two existing images prove equality by complete row+schema identity.
            # Recompute against the locked receiver before actual replacement.
            changed_names = []
            old_bytes = new_bytes = local_history = 0
            comparison = path if dedicated else shadow_path
            if comparison is not None:
                with _snapshot(Path(comparison)) as owner:
                    changed_names = changed if changed is not None else _changed_tables(owner, db)
                    sizes = ObjectSizes(owner)
                    new_bytes = sum(sizes.tree_bytes(t) for t in changed_names)
                    old_bytes = sum(result['cleaner_table_bytes'].get(t, 0) for t in changed_names)
                    local_history = source_footprint(owner, seed=False, history_only=True)['history_bytes']
            result.update(changed_cleaner_tables=changed_names, replaced_old_bytes=old_bytes,
                          replaced_new_bytes=new_bytes, local_history_bytes=local_history)
            return result, _legacy_restore_measure(db)
        if receiver is None:
            with _snapshot(operational) as db:
                footprint, (common_expansion, common_refs) = measure(db)
        else:
            footprint, (common_expansion, common_refs) = measure(receiver)
    base = file_bytes(path)
    if footprint and not dedicated:
        base = (sum(footprint['cleaner_table_bytes'].values()) + footprint['history_bytes']
                + footprint['seed_outbox_bytes'] + footprint['empty_schema_bytes'])
    if shadow_path is not None:
        base = max(base, file_bytes(shadow_path))
    # Both recoverable module images remain budgeted on the runtime volume.
    # The retained operational file itself is neither copied nor charged again.
    backup = base * 2
    new_image = base if phase == 'shadow' else 0
    local_work = backup + new_image + stage_bytes + 3 * max(backlog, admin_outbox_bytes) + reservations + incoming
    receiver_work = 0
    if migration:
        index = footprint['fact_link_index_bytes']
        history = footprint['history_bytes']
        expansion = local_expansion + common_expansion
        if phase in ('cutover', 'localize'):
            # New historical imports can increase the live and both recovery images.
            local_work += 4 * history
        # Free SQLite pages in the live generation are not credited. Keep room
        # for the new table/index pages AND the WAL or rollback journal. Initial
        # receiver-index creation can also need a sorter on the temporary FS.
        # Rebuilding a changed table can log its old pages and allocate/log
        # the entire new tree. Unchanged cleaner tables receive no DDL or inserts.
        receiver_work = footprint['replaced_old_bytes'] + 2 * footprint['replaced_new_bytes']
        receiver_work += 2 * (history + footprint['local_history_bytes'] + index + admin_outbox_bytes
                              + footprint['receiver_schema_bytes'])
        # Expansion is made durable on the receiving generation. Preserve the
        # native six-copy recovery allowance there, never on the runtime volume.
        if restore_inline:
            receiver_work += common_expansion * 6
        if local_refs or common_refs or (dedicated and admin_outbox_bytes):
            receiver_work += 3 * footprint['readback_rebuild_bytes'] + 2 * expansion
            local_work += footprint['readback_rebuild_bytes']
        local_work += index
    elif dedicated and not local_only and phase != 'handoff':
        receiver_work = 2 * file_bytes(operational) + incoming + reservations
    volumes = _volumes(runtime, operational, local_work, receiver_work, local_only=local_only)
    tightest = min(volumes, key=lambda v: v['free_bytes'] - v['required_bytes'])
    return dict(free_bytes=tightest['free_bytes'], required_bytes=tightest['required_bytes'],
                journal_bytes=base, backup_bytes=backup, migration_copy_bytes=new_image,
                stage_bytes=stage_bytes, pending_event_bytes=backlog, reserved_operation_bytes=reservations,
                incoming_growth_bytes=incoming, safety_bytes=SAFETY_BYTES, filesystems=volumes,
                phase=phase, scoped_source=footprint, receiver_work_bytes=receiver_work,
                runtime_work_bytes=local_work, recovery_image_reserve_bytes=backup,
                operational_sidecar_bytes=(file_bytes(operational) - operational.stat().st_size
                                           if operational is not None else None),
                administrative_outbox_bytes=admin_outbox_bytes,
                local_legacy_expansion_bytes=local_expansion, common_legacy_expansion_bytes=common_expansion,
                sufficient=all(v['sufficient'] for v in volumes))


def require_headroom(store, **kwargs):
    result = storage_budget(store, **kwargs)
    if not result['sufficient']:
        raise CleanerError('audit_storage_budget',
                           'Новая работа ожидает места для журналов, резервных копий и восстановления', 423)
    return result
