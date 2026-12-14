"""Setup and read-only UI projections for the existing cleaner service.

No worker, source adapter or background work is created by the web application.
"""
from __future__ import annotations

from contextlib import nullcontext
import os
import json
from pathlib import Path
import threading
import time

from packages.application.business_data_procedure_admission import admitted_thread, business_write_is_blocked, MaintenanceAdmissionBlocked
from packages.application.search_cluster_cleaner import KeywordCleaner
from packages.application.search_cluster_cleaner_store import CleanerStore
from packages.application.storage_registry import StoreRegistry
from packages.contracts.search_cluster_cleaner import Account, CleanerError, MODEL_CATALOG, Principal, Target, digest

STAGE_E_CONFIG_PATH=Path('/var/lib/wb-core/search-cluster-cleaner-admission/stage-e-config.json')

def stage_e_config_path():
    return Path(os.environ.get('CLEANER_STAGE_E_CONFIG_PATH') or STAGE_E_CONFIG_PATH)


class CleanerWeb:
    def __init__(self, cleaner: KeywordCleaner | None = None, *, generation: str = "", origin: str = "", approved_targets: list[dict] | None = None, batch_catalog_targets: list[Target] | None = None):
        self.cleaner = cleaner
        self.generation = generation
        self.origin = origin
        self._fixture_approved_targets = approved_targets
        if approved_targets is not None and batch_catalog_targets is None:
            # Existing synthetic fixtures supply exact approved pairs but no
            # network catalogue. Production always reads official WB detail.
            batch_catalog_targets=[Target(row['advert_id'],row['nm_id'],name=str(row.get('campaign_name') or ''),contract_verified=True)
                                   for row in approved_targets if row.get('state')=='verified']
        self._catalog_lock=threading.Lock()
        self._catalog_names={}
        self._catalog_error=None
        self._catalog_loading=False
        self._catalog_at=0.0
        self._batch_catalog_targets=batch_catalog_targets
        self._batch_search_keys=frozenset()
        self._batch_catalog_unknown=False
        self._batch_catalog_error=None
        self._batch_catalog_loading=False
        self._batch_catalog_at = time.monotonic() if batch_catalog_targets is not None else None
        self.worker_alive=None
        self.worker_status=None

    def _refresh_campaign_names(self, ids: list[int]) -> None:
        try:
            from packages.adapters.search_cluster_cleaner_wb import CleanerWbSource
            source=CleanerWbSource.from_env(self.require_service().account)
            found={}
            for offset in range(0,len(ids),50):
                for target in source._adverts(ids[offset:offset+50],source.monotonic()+30):
                    if target.name:found[target.key]=dict(name=target.name,unsupported_reason=target.unsupported_reason)
            if not found:raise ValueError('No exact campaign names returned')
            with self._catalog_lock:
                self._catalog_names=found;self._catalog_error=None;self._catalog_at=time.monotonic()
        except Exception:
            with self._catalog_lock:
                self._catalog_error='campaign_catalog_unavailable';self._catalog_at=time.monotonic()
        finally:
            with self._catalog_lock:self._catalog_loading=False

    def _campaign_catalog(self,ids:list[int],refresh:bool=False) -> tuple[dict,str|None,bool]:
        if self._fixture_approved_targets is not None:return {},None,False
        with self._catalog_lock:
            if not business_write_is_blocked(self.require_service().store.registry.runtime_dir) and not self._catalog_loading and (refresh or (not self._catalog_names and self._catalog_error is None)):
                self._catalog_loading=True
                try:
                    admitted_thread(self.require_service().store.registry.runtime_dir, target=self._refresh_campaign_names,args=(ids,),daemon=True,name='cleaner-campaign-catalog').start()
                except MaintenanceAdmissionBlocked:
                    self._catalog_loading=False
            return dict(self._catalog_names),self._catalog_error,self._catalog_loading

    @classmethod
    def from_env(cls, runtime_dir: Path, *, admission_dir: Path | None = None) -> "CleanerWeb":
        # No implicit identity, generation or admission from an old backup.
        values={key:os.environ.get(key,"").strip() for key in ('SELLER_PORTAL_CANONICAL_SUPPLIER_ID','CLEANER_ACCOUNT_SCOPE','CLEANER_OPERATIONAL_GENERATION','CLEANER_OWNER_USERNAME')}
        if not all(values.values()):
            try:
                stored=json.loads(stage_e_config_path().read_text(encoding='utf-8'))
                if set(stored)=={'seller_id','account_scope','generation','owner_username','approved_package_path'}:
                    values=dict(SELLER_PORTAL_CANONICAL_SUPPLIER_ID=stored['seller_id'],CLEANER_ACCOUNT_SCOPE=stored['account_scope'],CLEANER_OPERATIONAL_GENERATION=stored['generation'],CLEANER_OWNER_USERNAME=stored['owner_username'])
            except (OSError,ValueError,TypeError):pass
        seller,scope,generation=(values[k] for k in ('SELLER_PORTAL_CANONICAL_SUPPLIER_ID','CLEANER_ACCOUNT_SCOPE','CLEANER_OPERATIONAL_GENERATION'))
        if not all((seller, scope, generation)):
            return cls()
        locator = admission_dir
        if locator is None and (os.environ.get('CLEANER_STAGE_E_CONFIG_PATH') or stage_e_config_path().is_file()):
            locator = stage_e_config_path().parent
        cleaner = KeywordCleaner(CleanerStore(StoreRegistry(runtime_dir), admission_dir=locator), Account(seller, scope),
                                 owner_username=values['CLEANER_OWNER_USERNAME'])
        # Schema and baseline are installed by the governed Stage E bootstrap.
        # A web process must never turn a GET or a restart into a migration.
        return cls(cleaner, generation=generation, origin=os.environ.get("CLEANER_WEB_ORIGIN", "").strip())

    def require_service(self) -> KeywordCleaner:
        if self.cleaner is None:
            raise CleanerError("not_initialized", "Чистка ещё не настроена на сервере", 503)
        return self.cleaner

    def configuration(self, principal: Principal, *, _conn=None) -> dict:
        principal.require_read()
        cleaner = self.cleaner
        owner = bool(cleaner and cleaner.owner_username.strip())
        can_edit = owner and (principal.site_owner or principal.username.strip().casefold() == cleaner.owner_username.strip().casefold())
        generation_matches = False
        if cleaner:
            with nullcontext(_conn) if _conn is not None else cleaner.store.read() as c:
                settings = cleaner._settings(c)
                generation_matches = bool(self.generation and self.generation == settings["generation"])
        return dict(configured=bool(cleaner), owner_configured=owner,
                    generation_matches=generation_matches, can_edit=bool(can_edit and generation_matches),
                    command_scope=digest([cleaner.key if cleaner else "unconfigured", principal.username.strip().casefold()]))

    def require_mutation(self, principal: Principal) -> KeywordCleaner:
        cleaner = self.require_service()
        principal.require_owner(cleaner.owner_username)
        if ((cleaner.store.registry.runtime_dir/'cleaner-legacy-quiesce.json').exists()
                and not getattr(self,'service_owner',False)):
            raise CleanerError('cleaner_transition_in_progress','Приём команд чистки приостановлен для переключения',423)
        if not self.configuration(principal)["generation_matches"]:
            raise CleanerError("generation_mismatch", "Работа приостановлена до проверки восстановления", 409)
        return cleaner

    def _registry_ready(self, *, _conn=None) -> bool:
        """Read-only cutover gate for the explicit excluded 1→0 upgrade."""
        if not self.cleaner:return False
        from packages.application.change_registry_search_cluster import bidirectional_ready
        with nullcontext(_conn) if _conn is not None else self.cleaner.store.read() as c:
            return bidirectional_ready(c)

    def _require_registry_ready(self) -> None:
        if not self._registry_ready():
            raise CleanerError('registry_upgrade_required','Ручная чистка ожидает проверенного обновления реестра',503)

    def summary(self, principal: Principal) -> dict:
        principal.require_read()
        if not self.cleaner:
            return dict(configuration=self.configuration(principal), registry_ready=False, settings=dict(enabled=False, revision=None,
                        schedule_time="07:00", timezone="Asia/Yekaterinburg", baseline_ready=False, restore_hold=True),
                        last_scan=None, current_work=None, queued=[], pending_count=None, unresolved_count=None,
                        profile_required_count=None, target_holds=None, errors=["not_initialized"], indicator=True,
                        transport_enabled=False, profiles=[], models=sorted(MODEL_CATALOG))
        store = self.cleaner.store
        # One verified snapshot per response. In local mode audit_status
        # borrows the very same pinned connection, including the seal check.
        with store.audit_source() if store.separated else nullcontext(None) as local:
            with nullcontext(local) if local is not None else store.read() as c:
                if not c.in_transaction:
                    c.execute("BEGIN")
                result = self._summary_snapshot(principal, c)
        result['manual_worker_alive']=bool(self.worker_alive and self.worker_alive())
        result['manual_worker_state']=self.worker_status() if self.worker_status else 'not_attached'
        return result

    def _summary_snapshot(self, principal, c):
        config = self.configuration(principal, _conn=c)
        result = self.cleaner.summary(principal, _conn=c)
        if self.cleaner.store.separated:
            from packages.application.search_cluster_cleaner_audit_transport import audit_status
            result['audit_delivery']=audit_status(self.cleaner.store)
        result["inflight_count"] = c.execute("SELECT count(*) FROM cleaner_write_operations WHERE account=? AND state IN ('dispatching','submitted')", (self.cleaner.key,)).fetchone()[0]
        queued_work=c.execute("SELECT 1 FROM cleaner_runs WHERE account=? AND state IN ('queued','accepted','running') LIMIT 1",(self.cleaner.key,)).fetchone()
        active_batch=self.cleaner._active_manual_batch(c)
        latest_job=c.execute("SELECT facts FROM cleaner_events WHERE account=? AND kind='self_service_requested' ORDER BY sequence DESC LIMIT 1",(self.cleaner.key,)).fetchone()
        active_job=False
        if latest_job:
            job_id=json.loads(latest_job['facts'])['job_id']
            stage=c.execute("SELECT facts FROM cleaner_events WHERE account=? AND kind LIKE 'self_service_%' AND json_extract(facts,'$.job_id')=? ORDER BY sequence DESC LIMIT 1",(self.cleaner.key,job_id)).fetchone()
            facts=json.loads(stage['facts']) if stage else json.loads(latest_job['facts'])
            active_job=facts.get('state') not in {'complete','partial','failed','no_change'} or bool(facts.get('can_recheck'))
        result['manual_queue_busy']=bool(queued_work or active_batch or active_job)
        if not config["owner_configured"] or not config["generation_matches"] or not result["settings"]["baseline_ready"]:
            result["settings"]["enabled"] = False
        result.update(configuration=config, registry_ready=self._registry_ready(_conn=c),
                      profiles=self.profiles(principal, _conn=c), models=sorted(MODEL_CATALOG))
        result['last_manual_job']=None
        result['last_manual_batch']=None
        if config['can_edit']:
            recent=c.execute("SELECT request_id FROM cleaner_requests WHERE account=? AND actor=? AND route='manual-clean' ORDER BY created_at DESC,rowid DESC LIMIT 1",(self.cleaner.key,principal.username.strip().casefold())).fetchone()
            recent_batch=c.execute("SELECT request_id FROM cleaner_requests WHERE account=? AND actor=? AND route='manual-batches' ORDER BY created_at DESC,rowid DESC LIMIT 1",(self.cleaner.key,principal.username.strip().casefold())).fetchone()
            if recent:
                result['last_manual_job']=self.cleaner.manual_job(recent['request_id'],principal,_conn=c)
            if recent_batch:
                batch=self.cleaner.manual_batch_snapshot(recent_batch['request_id'],principal,_conn=c)
                result['last_manual_batch']={key:batch[key] for key in ('batch_id','state','stage','created_at','updated_at')}
        result["indicator"] = bool(result["indicator"] or not config["owner_configured"] or not config["generation_matches"] or not result["settings"]["baseline_ready"])
        return result

    def profiles(self, principal: Principal, *, _conn=None) -> list[dict]:
        principal.require_read()
        cleaner = self.require_service()
        with nullcontext(_conn) if _conn is not None else cleaner.store.read() as c:
            rows = c.execute("""SELECT nm_id FROM cleaner_profile_heads WHERE account=?
                UNION SELECT nm_id FROM cleaner_observations WHERE account=? ORDER BY nm_id""", (cleaner.key, cleaner.key)).fetchall()
            result = []
            for row in rows:
                profile = cleaner._profile(c, row["nm_id"])
                result.append(dict(nm_id=row["nm_id"], title=profile_title(profile, row["nm_id"]),
                                   ready=bool(profile), active_version=profile.version if profile else None,
                                   source=profile.source if profile else None, verified_at=profile.verified_at if profile else None))
            return result

    def targets(self, principal: Principal, *, refresh: bool = False) -> dict:
        """Reuse the exact CPM catalog proof for individual and batch UI."""
        projection=self.batch_eligibility(principal,refresh=refresh)
        items=[dict(advert_id=row['advert_id'],nm_id=row['nm_id'],campaign_name=row['campaign_name'],
                    product_title=row['product_title'],profile_ready=row['profile_ready'],
                    held_reason=row['reason'],eligible=row['eligible'],can_prepare=row.get('can_prepare',False),status=row['status'])
               for row in projection['items']]
        return dict(items=items,error=projection['error'],loading=projection['loading'])

    def _needs_catalog(self, identities):
        """A known exact manual grant does not depend on unrelated WB details."""
        store=self.require_service().store
        if not store.separated:
            return False
        from packages.application.search_cluster_cleaner_authority import CleanerAuthority
        auth=CleanerAuthority(store.admission_dir or stage_e_config_path().parent,store)
        grants=auth._read(auth.path)['grants'] if auth.path.exists() else {}
        return any(key not in grants or 'daily_origin' in grants[key]
                   for key in (f'{a}:{n}' for a,n in identities))

    def _restrict_manual_selection(self, rows, principal, search_keys):
        """Only project candidates. No profile or permission is published by a GET."""
        cleaner = self.require_service()
        store = cleaner.store
        if not store.separated:
            return None
        from collections import Counter
        from packages.application.search_cluster_cleaner_authority import CleanerAuthority
        auth = CleanerAuthority(store.admission_dir or stage_e_config_path().parent, store)
        if not auth.path.exists():
            return None
        permissions = auth._read(auth.path)
        policy = None
        if not principal.site_owner:
            try:
                policy = auth.manual_policy(permissions, cleaner, self.generation, principal.username.strip().casefold())
            except CleanerError:
                pass
        sizes = Counter(r['advert_id'] for r in rows if r['status']=='active')
        for row in rows:
            key = f"{row['advert_id']}:{row['nm_id']}"
            grant = permissions['grants'].get(key)
            if grant and 'daily_origin' not in grant:
                if row['eligible'] and (grant.get('revoked') is not False
                        or grant.get('rules_version') != cleaner.rules_version
                        or type(grant.get('expires_at')) not in (int,float) or grant['expires_at'] <= auth.clock()):
                    row.update(eligible=False, reason='dispatch_authority_revoked')
                continue
            if not row['eligible'] and row['reason'] != 'profile_required':
                continue
            candidate = row['status']=='active' and key in search_keys and sizes[row['advert_id']]==1
            if (key in permissions.get('daily_excluded', []) or grant and grant.get('revoked') is not False):
                row.update(eligible=False, reason='dispatch_authority_revoked')
            elif candidate and policy:
                row.update(eligible=False, can_prepare=True, reason='preparation_required')
            elif candidate or row['eligible'] and (grant or 'daily_onboarding' in permissions):
                row.update(eligible=False, reason='manual_grant_required', onboarding_blocked=candidate)
        return policy

    def start_manual_clean(self, payload: dict, principal: Principal) -> dict:
        cleaner=self.require_mutation(principal)
        # A lost POST response is retried with the same request ID while the
        # worker may already be busy. Let the service's durable idempotency
        # record return the exact earlier outcome before any fresh gating.
        request_id=payload.get('request_id') if isinstance(payload,dict) else None
        if isinstance(request_id,str):
            with cleaner.store.read() as c:
                saved=c.execute("SELECT route FROM cleaner_requests WHERE account=? AND actor=? AND request_id=?",
                                (cleaner.key,principal.username.strip().casefold(),request_id)).fetchone()
            if saved:
                if saved['route']=='manual-batches':
                    return cleaner.start_manual_batch(self._single_selection(payload),principal)
                return cleaner.start_manual_clean(payload,principal)
        self._require_registry_ready()
        state=self.worker_status() if self.worker_status else None
        if state and (state not in {'ready','busy'} or self.worker_alive and not self.worker_alive()
                      or state=='busy' and not self.worker_alive):
            raise CleanerError('manual_worker_unavailable','Исполнитель ручной чистки сейчас недоступен',503)
        listed=self.targets(principal)
        if listed['error'] or listed['loading']:
            raise CleanerError('manual_admission_unavailable','Не удалось проверить допуск ручной чистки',409)
        selected=next((row for row in listed['items'] if row['advert_id']==payload.get('advert_id') and row['nm_id']==payload.get('nm_id')),None)
        if selected and selected.get('can_prepare'):
            return self.start_manual_batch(self._single_selection(payload),principal)
        if not selected or not selected.get('eligible') or not selected['campaign_name'] or not selected['profile_ready'] or selected['held_reason']:
            raise CleanerError('manual_target_not_admitted','Эта пара кампании и товара недоступна для ручной чистки',409)
        return cleaner.start_manual_clean(payload,principal)

    @staticmethod
    def _single_selection(payload):
        return dict(request_id=payload.get('request_id'),selected_categories=['active'],
                    targets=[dict(advert_id=payload.get('advert_id'),nm_id=payload.get('nm_id'))])

    def _refresh_batch_catalog(self) -> None:
        try:
            from packages.adapters.search_cluster_cleaner_wb import CleanerWbSource
            source=CleanerWbSource.from_env(self.require_service().account)
            from packages.application.search_cluster_cleaner_batch_eligibility import eligibility_rows, checked_catalog
            targets,errors=checked_catalog(source)
            search_keys=frozenset(t.key for t in targets if t.payment_type=='cpm' and source.search_only(t))
            eligibility_rows(self.require_service(),self.generation,targets,fixture_admission=self._fixture_approved_targets)
            with self._catalog_lock:
                self._batch_catalog_targets=targets
                self._batch_search_keys=search_keys
                self._batch_catalog_unknown=bool(errors)
                self._batch_catalog_error=None
                self._batch_catalog_at=time.monotonic()
        except Exception:
            with self._catalog_lock:
                self._batch_catalog_targets=None
                self._batch_catalog_unknown=True
                self._batch_catalog_error='campaign_catalog_unavailable'
                self._batch_catalog_at=time.monotonic()
        finally:
            with self._catalog_lock:self._batch_catalog_loading=False

    def batch_eligibility(self, principal: Principal, *, refresh: bool = False) -> dict:
        principal.require_read()
        self.require_service()
        from packages.application.search_cluster_cleaner_batch_eligibility import category_contract, eligibility_rows
        if not self._registry_ready():
            empty_counts=dict(total=None,eligible=None,selectable_active=None,selectable_paused=None,
                              profile_required=None,ineligible=None,unknown=None)
            return dict(items=[],counts=empty_counts,loading=False,error='registry_upgrade_required',categories=category_contract())
        with self._catalog_lock:
            stale = self._batch_catalog_at is None or time.monotonic() - self._batch_catalog_at > 120
            if not business_write_is_blocked(self.require_service().store.registry.runtime_dir) and not self._batch_catalog_loading and (refresh or stale) and self._fixture_approved_targets is None:
                self._batch_catalog_loading=True
                self._batch_catalog_targets=None
                try:
                    admitted_thread(self.require_service().store.registry.runtime_dir,target=self._refresh_batch_catalog,daemon=True,name='cleaner-batch-catalog').start()
                except MaintenanceAdmissionBlocked:
                    self._batch_catalog_loading=False
            targets=self._batch_catalog_targets
            search_keys=self._batch_search_keys
            unknown=self._batch_catalog_unknown
            loading=self._batch_catalog_loading
            error=self._batch_catalog_error
        empty_counts=dict(total=None,eligible=None,selectable_active=None,selectable_paused=None,
                          profile_required=None,ineligible=None,unknown=None)
        if loading or targets is None:
            return dict(items=[],counts=empty_counts,loading=loading,error=None if loading else error or 'campaign_catalog_unavailable',categories=category_contract())
        try:
            rows=eligibility_rows(self.require_service(),self.generation,targets,fixture_admission=self._fixture_approved_targets)
            policy=self._restrict_manual_selection(rows,principal,search_keys)
        except CleanerError:
            return dict(items=[],counts=empty_counts,loading=False,error='manual_admission_unavailable',categories=category_contract())
        rows.sort(key=lambda row:({'active':0,'paused':1,'completed':2,'archive':3}.get(row['status'],4),
                                  row['campaign_name'].casefold(),row['advert_id'],row['nm_id']))
        counts=dict(total=len(rows),eligible=sum(row['eligible'] for row in rows),
                    preparing=sum(bool(r.get('can_prepare')) for r in rows),
                    onboarding_blocked=sum(bool(r.get('onboarding_blocked')) for r in rows),
                    selectable_active=sum((row['eligible'] or bool(row.get('can_prepare'))) and row['status']=='active' for row in rows),
                    selectable_paused=sum(row['eligible'] and row['status']=='paused' for row in rows),
                    profile_required=sum(row['reason']=='profile_required' for row in rows),
                    ineligible=sum(not row['eligible'] and not row.get('can_prepare') and row['reason']!='profile_required' for row in rows),
                    unknown=None if unknown else 0)
        return dict(items=rows,counts=counts,loading=False,error=None,onboarding_enabled=bool(policy),categories=category_contract())

    def start_manual_batch(self,payload:dict,principal:Principal) -> dict:
        cleaner=self.require_mutation(principal)
        request_id=payload.get('request_id') if isinstance(payload,dict) else None
        if isinstance(request_id,str):
            with cleaner.store.read() as c:
                saved=c.execute("SELECT 1 FROM cleaner_requests WHERE account=? AND actor=? AND request_id=? AND route='manual-batches'",(cleaner.key,principal.username.strip().casefold(),request_id)).fetchone()
            if saved:return cleaner.start_manual_batch(payload,principal)
        self._require_registry_ready()
        state=self.worker_status() if self.worker_status else None
        if state and (state not in {'ready','busy'} or self.worker_alive and not self.worker_alive()
                      or state=='busy' and not self.worker_alive):
            raise CleanerError('manual_worker_unavailable','Исполнитель ручной чистки сейчас недоступен',503)
        from packages.adapters.search_cluster_cleaner_wb import CleanerWbSource
        from packages.application.search_cluster_cleaner_batch_eligibility import eligibility_rows
        try:
            targets=payload.get('targets')
            if not isinstance(targets,list) or not targets:
                raise CleanerError('batch_selection_invalid','Выберите точные пары кампании и товара',422)
            identities=[]
            for row in targets:
                if (not isinstance(row,dict) or set(row)!={'advert_id','nm_id'}
                        or type(row['advert_id']) is not int or type(row['nm_id']) is not int
                        or row['advert_id']<=0 or row['nm_id']<=0):
                    raise CleanerError('batch_selection_invalid','Некорректная пара кампании и товара',422)
                identities.append((row['advert_id'],row['nm_id']))
            if len(identities)!=len(set(identities)):
                raise CleanerError('batch_selection_duplicate','Пара выбрана повторно',422)
            all_active=payload.get('all_active',False)
            if type(all_active) is not bool:
                raise CleanerError('batch_selection_invalid','Некорректный выбор активных кампаний',422)
            pauses=payload.get('paused_keys',[])
            if (not isinstance(pauses,list) or any(not isinstance(k,str) for k in pauses)
                    or len(pauses)!=len(set(pauses)) or not set(pauses)<={f'{a}:{n}' for a,n in identities}
                    or (all_active or 'paused_keys' in payload)
                    and bool(pauses)!=(payload.get('selected_categories')==['active','paused'])):
                raise CleanerError('batch_selection_invalid','Уточните выбранные кампании на паузе',422)
            ids=sorted({advert_id for advert_id,_ in identities})
            source=CleanerWbSource.from_env(cleaner.account)
            search_keys=frozenset()
            if all_active or self._needs_catalog(identities):
                from packages.application.search_cluster_cleaner_batch_eligibility import checked_catalog
                catalog,_=checked_catalog(source)
                search_keys=frozenset(t.key for t in catalog if t.payment_type=='cpm' and source.search_only(t))
            else:
                deadline=source.monotonic()+120
                statuses=source.count_statuses(deadline)
                allowed_ids={advert_id for advert_id,status in statuses.items() if status in {9,11}}
                if not set(ids)<=allowed_ids:
                    raise CleanerError('batch_target_ineligible','Выбранной кампании нет среди действующих или приостановленных WB',409)
                catalog=[]
                for offset in range(0,len(ids),50):catalog.extend(source._adverts(ids[offset:offset+50],deadline))
            snapshot=eligibility_rows(cleaner,self.generation,catalog,fixture_admission=self._fixture_approved_targets)
            policy=self._restrict_manual_selection(snapshot,principal,search_keys)
            selection=list(targets)
            chosen=set(identities)
            if all_active:
                if not policy:
                    raise CleanerError('manual_grant_required','Автоподключение выключено. Чистка всех активных не началась',409)
                # Replace the old view, including campaigns which have since paused.
                # Only a separately confirmed pause may enlarge the current active set.
                chosen={(r['advert_id'],r['nm_id']) for r in snapshot
                        if r['status']=='active' and (r['eligible'] or r.get('can_prepare'))}
                chosen.update((a,n) for a,n in identities if f'{a}:{n}' in pauses)
                selection=[dict(advert_id=a,nm_id=n) for a,n in sorted(chosen)]
            elif 'paused_keys' in payload:
                if any((r['advert_id'],r['nm_id']) in chosen and (r['status']=='paused') !=
                       (f"{r['advert_id']}:{r['nm_id']}" in pauses) for r in snapshot):
                    raise CleanerError('selected_status_changed','Статус выбранной кампании изменился. Проверьте выбор',409)
            pending=[f"{r['advert_id']}:{r['nm_id']}" for r in snapshot
                     if (r['advert_id'],r['nm_id']) in chosen and r.get('can_prepare')]
            preparation=dict(policy_id=policy['policy_id'],targets=pending) if pending else None
        except CleanerError:raise
        except Exception as exc:
            raise CleanerError('campaign_catalog_unavailable','Не удалось проверить текущие кампании WB',409) from exc
        return cleaner.start_manual_batch(payload,principal,snapshot=snapshot,selection=selection,preparation=preparation)

    def reviews(self, principal: Principal, **params) -> dict:
        cleaner = self.require_service()
        result = cleaner.reviews(principal, **params)
        with cleaner.store.read() as c:
            for item in result["items"]:
                profile = cleaner._profile(c, item["nm_id"])
                item.update(product_title=profile_title(profile, item["nm_id"]), profile_ready=bool(profile))
        return result

    def history(self, principal: Principal, **params) -> dict:
        cleaner = self.require_service()
        result = cleaner.history(principal, **params)
        with cleaner.store.read() as c:
            for item in result["items"]:
                review_id = item["facts"].get("review_id")
                if review_id:
                    row = c.execute("SELECT query,nm_id FROM cleaner_reviews WHERE account=? AND review_id=?", (cleaner.key, review_id)).fetchone()
                    if row:
                        item.update(query=row["query"], nm_id=row["nm_id"])
        return result


def profile_title(profile, nm_id: int) -> str:
    if profile is None:
        return f"Товар WB {nm_id}"
    models = ", ".join("iPhone " + model.replace("promax", "Pro Max").replace("pro", "Pro").replace("air", "Air") for model in profile.models)
    kind = {"clean": "Прозрачное стекло", "matte": "Матовое стекло", "anti": "Стекло антишпион"}[profile.kind]
    return f"{kind} · {models} · WB {nm_id}"
