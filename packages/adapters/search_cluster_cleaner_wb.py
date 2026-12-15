"""Validated manual-CPM WB port. set-minus has no redirect or automatic retry.

No adapter is instantiated by web routes. Production binding uses the canonical
server runtime and seller; the fixture constructor accepts only loopback URLs.
"""
from __future__ import annotations
import base64
import hashlib
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import http.client
import io
import logging
import math
import os
import threading
import time
from urllib import parse
from packages.adapters.wb_campaign_details import (
    CampaignDetailsError, campaign_details_version, confirmed_rows, read_campaign_batch,
)
from packages.adapters.official_api_runtime import load_runtime_config, DEFAULT_WB_API_TOKEN_ENV
from packages.contracts.search_cluster_cleaner import Account, CleanerError, Target, Snapshot, query_hash, utcnow
from packages.domain.search_cluster_sources import union_snapshot


def archived_minus_rejection(status, body, *, truncated=False, capture_error=''):
    """Recognize only WB's complete structured archived-preset rejection."""
    if status != 400 or truncated or capture_error or not isinstance(body, str):
        return False
    try:
        value = json.loads(body)
    except (ValueError, TypeError):
        return False
    return (isinstance(value, dict) and value.get('status') == 400
            and value.get('title') == 'failed to set norm query minus'
            and value.get('origin') == 'camp-api-public-cache'
            and isinstance(value.get('detail'), str)
            and value['detail'].startswith('cannot exclude archived presets: ')
            and bool(value['detail'][len('cannot exclude archived presets: '):].strip()))


class WbReadError(CleanerError):
    def __init__(self,code,status=None,retry_after=0,*,endpoint='',category=''):
        super().__init__(code,'WB: '+code,503)
        self.status,self.retry_after,self.endpoint,self.category=status,retry_after,endpoint,category


@dataclass(frozen=True)
class WriteResponse:
    status: int | None
    retry_after: float = 0
    error: str = ''
    request_id: str = ''
    request_id_header: str = ''
    body_prefix_sha256: str = ''
    body_excerpt: str = ''
    body_truncated: bool = False
    body_capture_error: str = ''


ERROR_BODY_LIMIT = 8192
ERROR_BODY_EXCERPT_LIMIT = 2048
STATS_WINDOW_DAYS = 7
LOG=logging.getLogger(__name__)


class AccountLimiter:
    _instances={};_registry_lock=threading.Lock()
    @classmethod
    def shared(cls,account):
        with cls._registry_lock:return cls._instances.setdefault(account,cls())
    def __init__(self,*,monotonic=time.monotonic,sleep=time.sleep,interval=0.5):
        self.monotonic,self.sleep,self.interval=monotonic,sleep,interval;self.next_at=0;self.stats_at=0;self.lock=threading.Lock()
    def wait(self,deadline,*,statistics=False):
        with self.lock:
            now=self.monotonic();delay=max(0,self.next_at-now,(self.stats_at-now) if statistics else 0)
            if now+delay>=deadline:raise WbReadError('read_budget')
            if delay:self.sleep(delay)
            self.next_at=self.monotonic()+self.interval
            if statistics:self.stats_at=self.monotonic()+6.1
    def backoff(self,seconds):
        with self.lock:self.next_at=max(self.next_at,self.monotonic()+max(0,seconds))


class DeadlineRaw(io.RawIOBase):
    def __init__(self,sock,deadline,monotonic):
        self.sock,self.deadline,self.monotonic=sock,deadline,monotonic
        self.file=sock.makefile('rb',buffering=0)
    def close(self):
        self.file.close();super().close()
    def readable(self):return True
    def readinto(self,buffer):
        remaining=self.deadline-self.monotonic()
        if remaining<=0:raise TimeoutError('WB receive deadline')
        self.sock.settimeout(remaining)
        return self.file.readinto(buffer)


class DeadlineSocket:
    def __init__(self,sock,deadline,monotonic):self.sock,self.deadline,self.monotonic=sock,deadline,monotonic
    def makefile(self,*args,**kwargs):return io.BufferedReader(DeadlineRaw(self.sock,self.deadline,self.monotonic))


def activity_by_pair(payload, targets, first, last):
    """Only exact day/app/nm evidence. Omitted rows are not confirmed zeros."""
    result = {t.key: 'unavailable' for t in targets}
    if not isinstance(payload, list):
        raise WbReadError('fullstats_malformed')
    by_advert = {}
    for row in payload:
        if not isinstance(row, dict) or type(row.get('advertId')) is not int:
            raise WbReadError('fullstats_malformed')
        by_advert.setdefault(row['advertId'], []).append(row)
    for target in targets:
        rows = by_advert.get(target.advert_id, [])
        if not rows:
            continue
        active = observed = incomplete = False
        try:
            row, = rows
            if not isinstance(row['days'], list):
                raise ValueError
            for day in row['days']:
                stamp = datetime.fromisoformat(day['date'].replace('Z', '+00:00'))
                if not first <= stamp.date() <= last or not isinstance(day['apps'], list):
                    raise ValueError
                for app in day['apps']:
                    if not isinstance(app['nms'], list):
                        raise ValueError
                    for item in app['nms']:
                        if type(item['nmId']) is not int or item['nmId'] <= 0:
                            raise ValueError
                        # WB can report associated products in fullstats even for a
                        # one-SKU campaign. Only the independently verified SKU counts.
                        if item['nmId'] != target.nm_id:
                            continue
                        views, spend = item.get('views'), item.get('sum')
                        if views is not None and (type(views) is not int or views < 0):
                            raise ValueError
                        if spend is not None and (type(spend) not in (int, float) or not math.isfinite(spend) or spend < 0):
                            raise ValueError
                        observed = True
                        incomplete |= views is None or spend is None
                        if (views or 0) > 0 or (spend or 0) > 0:
                            active = True
        except (KeyError, ValueError, AttributeError, TypeError, OverflowError):
            result[target.key] = 'invalid'
        else:
            if active:
                result[target.key] = 'active'
            elif observed and not incomplete:
                result[target.key] = 'waiting'
    return result


class CleanerWbSource:
    def __init__(self,*,account,runtime,limiter=None,clock=utcnow,monotonic=time.monotonic,fixture=False):
        url=parse.urlparse(runtime.base_url)
        valid=url.scheme=='https' and url.netloc=='advert-api.wildberries.ru' and not url.path
        if fixture:valid=url.scheme=='http' and url.hostname in {'127.0.0.1','::1'} and not url.path
        if not valid:raise CleanerError('account_mismatch','Неподтверждённый адрес WB')
        self.account,self.runtime,self.clock,self.monotonic=account,runtime,clock,monotonic
        self.campaign_version = campaign_details_version()
        self.limiter=limiter or AccountLimiter.shared(account.key)
        self.initial_empty_policy=None
        self._search_pairs = set()
        self._first_fill = None
        self.daily_auto_targets = set()
        self._slot=None;self._target_deadline=None
        self.timeout=min(float(runtime.timeout_seconds),20)
        if self.timeout<=0:raise CleanerError('invalid_timeout','Неверный таймаут')

    @classmethod
    def from_env(cls,account):
        runtime=load_runtime_config(token_env_var=DEFAULT_WB_API_TOKEN_ENV,default_base_url='https://advert-api.wildberries.ru',base_url_env_var='WB_ADVERT_API_BASE_URL')
        try:
            body=runtime.token.split('.')[1];claims=json.loads(base64.urlsafe_b64decode(body+'='*(-len(body)%4)))
            if (claims.get('sid')!=account.seller_id or os.environ.get('SELLER_PORTAL_CANONICAL_SUPPLIER_ID')!=account.seller_id
                    or os.environ.get('CLEANER_ACCOUNT_SCOPE')!=account.account_scope
                    or os.environ.get('CHANGE_REGISTRY_ACCOUNT_SCOPE',account.account_scope)!=account.account_scope):raise ValueError()
        except (ValueError,IndexError,TypeError):raise CleanerError('account_mismatch','Каноническая привязка токена не совпала',403)
        return cls(account=account,runtime=runtime)

    @contextmanager
    def target_attempt(self):
        previous=self._target_deadline
        self._target_deadline=min(previous,self.monotonic()+120) if previous is not None else self.monotonic()+120
        try:yield
        finally:self._target_deadline=previous

    def require_target_budget(self):
        if self._target_deadline is not None and self.monotonic()>=self._target_deadline:raise WbReadError('target_budget')

    def _retry_after(self,headers):
        raw=headers.get('Retry-After','0')
        try:return max(0,float(raw))
        except ValueError:
            try:return max(0,(parsedate_to_datetime(raw)-datetime.now(timezone.utc)).total_seconds())
            except (ValueError,TypeError):return 60

    @staticmethod
    def _safe_request_id(candidate):
        if isinstance(candidate,str) and len(candidate)<=200 and all(c.isalnum() or c in '._:-' for c in candidate):
            return candidate
        return ''

    def _error_body(self,response):
        """Capture a bounded, redacted diagnostic receipt for a rejected write."""
        raw=response.read(ERROR_BODY_LIMIT+1)
        truncated=len(raw)>ERROR_BODY_LIMIT
        raw=raw[:ERROR_BODY_LIMIT]
        text=raw.decode('utf-8','replace')
        try: payload=json.loads(text)
        except ValueError: payload={}
        request_id=self._safe_request_id(payload.get('request_id',payload.get('requestId','')) if isinstance(payload,dict) else '')
        # A response must never turn an authentication token into operational
        # evidence.  Redact the exact runtime token first, then common bearer
        # and JSON token shapes which can be echoed by a proxy.
        if self.runtime.token:
            text=text.replace(self.runtime.token,'[redacted]')
        import re
        text=re.sub(r'(?i)(authorization\s*[:=]\s*)(?:bearer\s+)?[^\s,;"}]+',r'\1[redacted]',text)
        text=re.sub(r'(?i)("(?:authorization|token|access_token|api[_-]?key)"\s*:\s*")(?:bearer\s+)?[^"]*',r'\1[redacted]',text)
        return dict(request_id=request_id,body_prefix_sha256=hashlib.sha256(raw).hexdigest(),body_excerpt=text[:ERROR_BODY_EXCERPT_LIMIT],body_truncated=truncated)

    def _call(self,method,path,payload=None,*,deadline,write=False):
        endpoint=path.split('?',1)[0].rsplit('/',1)[-1]
        statistics=path.endswith('/normquery/stats')
        if self._target_deadline is not None:deadline=min(deadline,self._target_deadline)
        if not write:self.limiter.wait(deadline,statistics=statistics)
        # WB stats may return its own 504 after ~10s. Let the read observe that
        # status while keeping the one-shot set-minus write budget unchanged.
        budget=max(self.timeout,25) if statistics and not self.runtime.base_url.startswith('http://') else self.timeout
        deadline=min(deadline,self.monotonic()+budget)
        timeout=min(budget,deadline-self.monotonic())
        if timeout<=0:raise WbReadError('read_budget',endpoint=endpoint,category='budget')
        parsed=parse.urlparse(self.runtime.base_url)
        connection_cls=http.client.HTTPSConnection if parsed.scheme=='https' else http.client.HTTPConnection
        connection=connection_cls(parsed.hostname,parsed.port,timeout=timeout)
        # Absolute receive deadline applies to every recv, including headers and
        # trickling bodies; a per-socket timeout alone is insufficient.
        monotonic=self.monotonic
        connection.response_class=lambda sock,**kw: http.client.HTTPResponse(DeadlineSocket(sock,deadline,monotonic),**kw)
        body=None if payload is None else json.dumps(payload,ensure_ascii=False).encode()
        try:
            connection.request(method,path,body=body,headers={'Authorization':self.runtime.token,'Content-Type':'application/json','Accept':'application/json'})
            response=connection.getresponse()
            status=response.status;delay=self._retry_after(response.headers)
            if status==429:self.limiter.backoff(max(delay,1))
            if write:
                if status==200:return WriteResponse(status,delay)
                request_id_header=self._safe_request_id(response.headers.get('X-Request-ID',response.headers.get('Request-ID','')))
                try:receipt=self._error_body(response)
                except (TimeoutError,ConnectionError,OSError,http.client.HTTPException):
                    # The HTTP status is still durable receipt evidence.  A body
                    # read failure must not erase it or suppress independent
                    # get-minus readback.
                    return WriteResponse(status,delay,'http_error',request_id_header=request_id_header,body_capture_error='body_capture_failed')
                body=receipt['body_excerpt'].casefold()
                validation=(status==400 and 'norm_query' in body
                            and ('not valid' in body or 'invalid' in body or 'невалид' in body))
                validation = validation or archived_minus_rejection(status, receipt['body_excerpt'], truncated=receipt['body_truncated'])
                return WriteResponse(status,delay,'validation_rejected' if validation else 'http_error',
                    request_id=receipt.pop('request_id'),request_id_header=request_id_header,**receipt)
            if status!=200:
                if statistics and (status in {408,429} or 500<=status<=599):
                    self.limiter.backoff(max(delay,10))
                code=({401:'unauthorized',403:'forbidden',429:'rate_limited'}.get(status)
                      or ('source_temporarily_unavailable' if status==408 or 500<=status<=599 else 'http_error'))
                LOG.warning('cleaner WB read failed endpoint=%s category=http status=%d',endpoint,status)
                raise WbReadError(code,status,delay,endpoint=endpoint,category='http')
            raw=response.read(16*1024*1024+1)
            if len(raw)>16*1024*1024 or self.monotonic()>deadline:raise WbReadError('read_budget',endpoint=endpoint,category='budget')
            try:return json.loads(raw)
            except ValueError:raise WbReadError('response_malformed')
        except (TimeoutError,ConnectionError,OSError,http.client.HTTPException):
            if write:return WriteResponse(None,0,'transport_ambiguous')
            LOG.warning('cleaner WB read failed endpoint=%s category=transport',endpoint)
            raise WbReadError('source_temporarily_unavailable',endpoint=endpoint,category='transport') from None
        finally:connection.close()

    def _adverts(self,ids,deadline,*,strict=True,first_fill_times=None):
        self._first_fill = None
        def read():
            return read_campaign_batch(lambda path: self._call('GET', path, deadline=deadline),
                                       self.campaign_version, ids)
        try:
            body = read()
            if self.campaign_version == 'v3' and strict:
                body = confirmed_rows(body, read())
        except CampaignDetailsError as exc:
            raise WbReadError('adverts_malformed') from exc
        invalid = body.get('invalid_ids', []) if isinstance(body, dict) else []
        if invalid and strict:
            raise WbReadError('adverts_unconfirmed')
        if not isinstance(body,dict) or not isinstance(body.get('adverts'),list):raise WbReadError('adverts_malformed')
        result=[];seen=set()
        self._search_pairs = {key for key in self._search_pairs if key[0] not in ids}
        for ad in body['adverts']:
            if not isinstance(ad,dict) or type(ad.get('id')) is not int or ad['id'] not in ids or ad['id'] in seen:raise WbReadError('adverts_identity')
            seen.add(ad['id']);settings=ad.get('settings');nms=ad.get('nm_settings')
            if (not isinstance(settings,dict) or not isinstance(settings.get('payment_type'),str) or not isinstance(ad.get('bid_type'),str)
                    or type(ad.get('status')) is not int or not isinstance(nms,list) or not nms):raise WbReadError('adverts_malformed')
            nm_seen=set()
            for item in nms:
                if not isinstance(item,dict) or type(item.get('nm_id')) is not int or item['nm_id']<=0 or item['nm_id'] in nm_seen:raise WbReadError('adverts_nm_identity')
                nm_seen.add(item['nm_id'])
                placements = settings.get('placements')
                if (len(nms) == 1 and isinstance(placements, dict)
                        and placements.get('search') is True and placements.get('recommendations') is False
                        and placements.get('combined', False) is False
                        and set(placements) <= {'search','recommendations','combined'}):
                    self._search_pairs.add((ad['id'], item['nm_id']))
                    # Only a strict, exact campaign refresh can qualify the next
                    # snapshot. A catalog page must not supply stale provenance.
                    key = f"{ad['id']}:{item['nm_id']}"
                    if first_fill_times is not None and strict and len(ids) == 1:
                        first_fill_times[key] = ad.get('timestamps')
                bid_evidence = ''
                if self.campaign_version == 'v3':
                    bid_evidence = json.dumps(item['bids_kopecks'], sort_keys=True, separators=(',', ':'))
                result.append(Target(ad['id'], item['nm_id'], settings['payment_type'], ad['bid_type'],
                                     ad['status'], str(settings.get('name','')), ad['bid_type']=='manual',
                                     campaign_bid_evidence=bid_evidence))
        missing=sorted(set(ids)-seen-set(invalid))
        if missing and strict:raise WbReadError('adverts_missing')
        if strict:
            return result
        errors = ['adverts_missing:'+str(i) for i in missing]
        errors.extend('adverts_unconfirmed:'+str(i) for i in invalid)
        return result, errors

    def count_statuses(self,deadline):
        """Validate the complete official campaign-ID set before exact detail reads."""
        payload=self._call('GET','/adv/v1/promotion/count',deadline=deadline)
        if not isinstance(payload,dict) or type(payload.get('all')) is not int or not isinstance(payload.get('adverts'),list):raise WbReadError('count_malformed')
        ids=[];statuses={}
        for group in payload['adverts']:
            if (not isinstance(group,dict) or type(group.get('count')) is not int or type(group.get('status')) is not int
                    or type(group.get('type')) is not int or not isinstance(group.get('advert_list'),list) or group['count']!=len(group['advert_list'])):raise WbReadError('count_malformed')
            for item in group['advert_list']:
                if not isinstance(item,dict) or type(item.get('advertId')) is not int or item['advertId']<=0:raise WbReadError('count_identity')
                ids.append(item['advertId']);statuses[item['advertId']]=group['status']
        if len(ids)!=len(set(ids)) or len(ids)!=payload['all']:raise WbReadError('count_incomplete')
        return statuses

    def catalog(self, *, with_statuses=False):
        deadline=self.monotonic()+120
        statuses=self.count_statuses(deadline)
        ids=sorted(statuses)
        targets=[];errors=[]
        for offset in range(0,len(ids),50):
            try:
                values,missing=self._adverts(ids[offset:offset+50],deadline,strict=False)
                if self.campaign_version == 'v3':
                    changed = {t.advert_id for t in values if statuses[t.advert_id] != t.status}
                    values = [t for t in values if t.advert_id not in changed]
                    missing.extend('adverts_unconfirmed:'+str(i) for i in sorted(changed))
                targets.extend(values);errors.extend(missing)
            except WbReadError as exc:
                if exc.code in {'unauthorized','forbidden'}:raise
                errors.append(exc.code)
        return (targets,errors,statuses) if with_statuses else (targets,errors)

    def search_only(self, target):
        return (target.advert_id, target.nm_id) in self._search_pairs

    def daily_activity(self, targets, day):
        """One bounded read per <=50 newly discovered campaigns, not per SKU."""
        first = day - timedelta(days=30)
        result = {}
        deadline = self.monotonic() + 75
        for offset in range(0, len(targets), 50):
            group = targets[offset:offset+50]
            if offset:
                # WB fullstats allows one request per 20 seconds.
                if self.monotonic() + 21 >= deadline:
                    break
                time.sleep(21)
            query = parse.urlencode(dict(ids=','.join(str(t.advert_id) for t in group),
                                         beginDate=first.isoformat(), endDate=day.isoformat()))
            try:
                rows = self._call('GET', '/adv/v3/fullstats?' + query, deadline=deadline)
                result.update(activity_by_pair(rows, group, first, day))
            except WbReadError:
                break
        return result

    def refresh_target(self,target):
        times = {}
        values=self._adverts([target.advert_id],self.monotonic()+120,first_fill_times=times)
        actual=next((v for v in values if v.nm_id==target.nm_id),None)
        if actual is None or actual.unsupported_reason:raise WbReadError('target_changed')
        if target.key in self.daily_auto_targets and (actual.status != 9 or not self.search_only(actual)):
            raise WbReadError('target_changed')
        if target.key in self.daily_auto_targets and target.key in times:
            self._first_fill = (actual, times[target.key])
        # Full campaign membership is returned separately for exact preflight CAS.
        return actual,tuple(sorted(v.nm_id for v in values))

    def _pair(self,body,key,target,*,camel=False):
        aid,nid=('advertId','nmId') if camel else ('advert_id','nm_id')
        if not isinstance(body,dict) or not isinstance(body.get(key),list) or len(body[key])!=1:raise WbReadError('pair_missing_or_malformed')
        row=body[key][0]
        if not isinstance(row,dict) or type(row.get(aid)) is not int or type(row.get(nid)) is not int or row[aid]!=target.advert_id or row[nid]!=target.nm_id:raise WbReadError('pair_identity')
        return row

    def snapshot(self,target):
        refreshed, self._first_fill = self._first_fill, None
        campaign_times = refreshed[1] if refreshed and refreshed[0] == target else None
        deadline=self.monotonic()+120;times={}
        pair={'advert_id':target.advert_id,'nm_id':target.nm_id}
        listing=self._pair(self._call('POST','/adv/v0/normquery/list',{'items':[{'advertId':target.advert_id,'nmId':target.nm_id}]},deadline=deadline),'items',target,camel=True).get('normQueries');times['list']=self.clock()
        # Persist the exact pair before /stats or /get-minus can time out.
        if self.initial_empty_policy and isinstance(listing, dict):
            for state in ('excluded', 'archived'):
                values = listing.get(state)
                if isinstance(values, list) and any(isinstance(q, str) and q.strip() for q in values):
                    self.initial_empty_policy.observe_prior(target, archived=state == 'archived')
                    break
        day=datetime.fromisoformat(self.clock().replace('Z','+00:00')).date()
        stats=self._pair(self._call('POST','/adv/v0/normquery/stats',{'from':(day-timedelta(days=STATS_WINDOW_DAYS-1)).isoformat(),'to':day.isoformat(),'items':[pair]},deadline=deadline),'stats',target).get('stats');times['statistics']=self.clock()
        if not isinstance(stats,list) or any(not isinstance(v,dict) or not isinstance(v.get('norm_query'),str) for v in stats):raise WbReadError('statistics_malformed')
        minus_body=self._call('POST','/adv/v0/normquery/get-minus',{'items':[pair]},deadline=deadline);times['minus']=self.clock()
        # The exact pair was identified by list/statistics, but an omitted
        # get-minus pair is not evidence of an empty full minus set. Keep the
        # independently validated keys for a read-only preliminary report.
        omitted=minus_body=={'items':[]}
        minus=None if omitted else self._pair(minus_body,'items',target).get('norm_queries')
        snapshot=union_snapshot(target,list_entry=listing,stats_queries=[v['norm_query'] for v in stats],minus_queries=minus,observed_at=self.clock(),source_times=times)
        if omitted:
            snapshot=replace(snapshot,reasons=tuple('minus_pair_omitted' if reason=='minus_missing_or_malformed' else reason for reason in snapshot.reasons))
        if not self.initial_empty_policy:
            return snapshot
        return self.initial_empty_policy.resolve(snapshot, campaign_times=campaign_times)

    def read_minus(self,target):
        body=self._call('POST','/adv/v0/normquery/get-minus',{'items':[{'advert_id':target.advert_id,'nm_id':target.nm_id}]},deadline=self.monotonic()+20)
        rows=self._pair(body,'items',target).get('norm_queries')
        if not isinstance(rows,list):raise WbReadError('minus_missing_or_malformed')
        for q in rows:query_hash(q)
        if len(rows)!=len(set(rows)):raise WbReadError('minus_duplicate_query')
        return tuple(rows),self.clock()

    def reserve_write(self):
        deadline=self.monotonic()+120
        if self._target_deadline is not None:deadline=min(deadline,self._target_deadline)
        self.limiter.wait(deadline)
        self.require_target_budget()
        self._slot=object()
        return self._slot

    def set_minus_once(self,target,queries,slot):
        if slot is None or slot is not self._slot:raise CleanerError('write_slot_missing','Нет выделенного сетевого слота')
        self._slot=None
        # The official full-set endpoint accepts [] to remove the final minus
        # phrase. The guarded writer still requires at least one proven change.
        if len(queries)>1000 or len(queries)!=len(set(queries)):raise CleanerError('invalid_full_set','Неверный полный список')
        for query in queries:query_hash(query)
        return self._call('POST','/adv/v0/normquery/set-minus',{'advert_id':target.advert_id,'nm_id':target.nm_id,'norm_queries':list(queries)},deadline=self.monotonic()+self.timeout,write=True)
