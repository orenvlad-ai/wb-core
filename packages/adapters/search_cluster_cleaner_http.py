"""Narrow authenticated HTTP boundary. All reads use saved operational state."""
from __future__ import annotations

import hmac
import http.client
from http import HTTPStatus
import json
import re
import sqlite3
from urllib.parse import parse_qs

from packages.contracts.search_cluster_cleaner import CleanerError, Principal

PREFIX = "/v1/sheet-vitrina-v1/ads/keyword-cleaner"
MAX_BODY = 65536
MAX_BATCH_BODY = 262144  # The exact selection is bounded; WB reads remain 50 IDs per call.


def handles(path: str) -> bool:
    return path == PREFIX or path.startswith(PREFIX + "/")


def dispatch(handler, parsed, web, *, auth_config, authenticated_user, has_ads, write_json):
    """Auth functions are supplied by the established web-session boundary."""
    if getattr(web, 'service_address', None):
        return proxy(handler, web.service_address, write_json)
    def respond(status, payload):
        write_json(handler, HTTPStatus(status), payload, extra_headers={"Cache-Control": "private, no-store"})

    def saved_response(result,request_id):
        from packages.application.operator_cleaner_operations import receipt
        try:acceptance=receipt(web,principal,request_id)
        except (ValueError,TypeError) as exc:
            # Source may already be committed: a failed projection is unknown,
            # never a client precommit rejection that permits another command.
            raise CleanerError('receipt_unavailable','Квитанция пока недоступна. Читаем ту же команду.',503) from exc
        return dict(result,acceptance=acceptance) if acceptance else dict(result)

    path = parsed.path[len(PREFIX):]
    payload = {}
    try:
        config = auth_config()
        user = authenticated_user(handler, config) if config["enabled"] else None
        principal = Principal(str((user or {}).get("username") or ""), bool(user), bool(config["enabled"]),
                              bool(user and has_ads(user)), bool(user and user.get('trusted_bootstrap_owner') is True))
        principal.require_read()
        query = parse_qs(parsed.query, keep_blank_values=True)
        if handler.command == "GET":
            if path == '/controversial.csv':
                data=web.require_service().controversial_csv(principal)
                handler.send_response(200)
                handler.send_header('Content-Type','text/csv; charset=utf-8')
                handler.send_header('Content-Disposition','attachment; filename="keyword-cleaner-controversial.csv"')
                handler.send_header('Content-Length',str(len(data)))
                handler.send_header('Cache-Control','private, no-store')
                handler.send_header('X-Content-Type-Options','nosniff')
                handler.end_headers();handler.wfile.write(data)
                return
            if path == "/summary":
                result = web.summary(principal)
            elif path == "/targets":
                result = web.targets(principal,refresh=query.get('refresh',['0'])[0]=='1')
            elif path == "/manual-batches/eligibility":
                result = web.batch_eligibility(principal,refresh=query.get('refresh',['0'])[0]=='1')
            elif path == '/daily-schedules':
                from packages.application.search_cluster_cleaner_daily import schedules
                result = schedules(web.require_service(),principal,web.generation)
            elif path == '/daily-schedules/history':
                from packages.application.search_cluster_cleaner_daily import history
                result = history(web.require_service(),principal,saved_only=query.get('view')==['list'])
            elif match := re.fullmatch(r"/manual-batches/([A-Za-z0-9_.:-]{8,120})/items/([0-9]{1,5})", path):
                from packages.application.search_cluster_cleaner_batch import batch_item_detail
                result = batch_item_detail(web.require_service(),match[1],int(match[2]),principal)
            elif match := re.fullmatch(r"/manual-batches/([A-Za-z0-9_.:-]{8,120})", path):
                from packages.application.search_cluster_cleaner_batch import batch_status
                result = saved_response(batch_status(web.require_service(),match[1],principal),match[1])
            elif path == "/reviews":
                result = web.reviews(principal, cursor=query.get("cursor", [""])[0], limit=int(query.get("limit", [50])[0]))
            elif path == "/history":
                result = web.history(principal, cursor=int(query.get("cursor", [0])[0]), limit=int(query.get("limit", [50])[0]))
            elif match := re.fullmatch(r"/requests/([A-Za-z0-9_.:-]{8,120})", path):
                result = saved_response(web.require_service().get_request(match[1], principal),match[1])
            elif match := re.fullmatch(r"/runs/([A-Za-z0-9-]{1,120})", path):
                result = web.require_service().run_detail(match[1], principal)
            elif match := re.fullmatch(r"/manual-clean/([A-Za-z0-9_.:-]{8,120})", path):
                result = saved_response(web.require_service().manual_job(match[1], principal),match[1])
            elif match := re.fullmatch(r"/profiles/([1-9][0-9]{0,15})", path):
                result = web.require_service().get_profile(int(match[1]), principal)
            else:
                raise CleanerError("not_found", "Страница не найдена", 404)
            respond(200, result)
            return

        if handler.command != "POST":
            raise CleanerError("method_not_allowed", "Метод не поддерживается", 405)
        origin = str(handler.headers.get("Origin") or "").strip()
        site = str(handler.headers.get("Sec-Fetch-Site") or "").strip().lower()
        # Hosted origin is server-owned. Local fixture origin comes from the
        # listening socket, never from client Host/X-Forwarded-* headers.
        host, port = handler.server.server_address[:2]
        expected_origin = web.origin or (f"http://{host}:{port}" if host == "127.0.0.1" else "")
        if not (origin and expected_origin and hmac.compare_digest(origin, expected_origin)
                and site not in {"cross-site", "same-site"}
                and handler.headers.get("X-WB-Keyword-Cleaner-CSRF") == "1"
                and str(handler.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower() == "application/json"):
            raise CleanerError("csrf_failed", "Не удалось проверить источник команды. Обновите страницу", 403)
        cleaner = web.require_mutation(principal)
        length = int(handler.headers.get("Content-Length", "0"))
        body_limit = MAX_BATCH_BODY if path == '/manual-batches' else MAX_BODY
        if length <= 0 or length > body_limit or handler.headers.get("Transfer-Encoding"):
            raise CleanerError("invalid_body", "Некорректный размер команды", 413 if length > body_limit else 400)
        payload = json.loads(handler.rfile.read(length).decode("utf-8"))
        if not isinstance(payload, dict):
            raise CleanerError("invalid_body", "Команда должна быть объектом", 400)
        allowed = {"request_id"}
        if path == "/settings":
            allowed |= {"expected_revision", "enabled", "schedule_time"}
            operation = lambda: cleaner.update_settings(payload, principal)
        elif path == '/daily-schedules':
            allowed |= {'expected_revision','schedules'}
            from packages.application.search_cluster_cleaner_daily import save_schedules
            operation = lambda: save_schedules(cleaner,principal,web.generation,payload)
        elif path == "/runs":
            allowed |= {"advert_id", "nm_id"}
            operation = lambda: cleaner.start_run(payload, principal)
        elif path == "/manual-clean":
            allowed |= {"advert_id", "nm_id"}
            operation = lambda: web.start_manual_clean(payload, principal)
        elif path == "/manual-batches":
            allowed |= {"selected_categories", "targets", "all_active", "paused_keys"}
            operation = lambda: web.start_manual_batch(payload, principal)
        elif match := re.fullmatch(r"/manual-batches/([A-Za-z0-9_.:-]{8,120})/resume", path):
            operation = lambda: cleaner.resume_drift_batch(match[1], payload, principal)
        elif match := re.fullmatch(r"/manual-clean/([A-Za-z0-9_.:-]{8,120})/recheck", path):
            operation = lambda: cleaner.recheck_manual_job(match[1], payload, principal)
        elif match := re.fullmatch(r"/reviews/([A-Za-z0-9-]{1,120})/decision", path):
            allowed |= {"expected_revision", "decision"}
            operation = lambda: cleaner.decide(match[1], payload, principal)
        elif match := re.fullmatch(r"/profiles/([1-9][0-9]{0,15})/(versions|activate)", path):
            allowed |= {"expected_revision", "profile" if match[2] == "versions" else "version"}
            operation = (lambda: cleaner.create_profile(int(match[1]), payload, principal)) if match[2] == "versions" else (lambda: cleaner.activate_profile(int(match[1]), payload, principal))
        else:
            raise CleanerError("not_found", "Команда не найдена", 404)
        if set(payload) - allowed:
            raise CleanerError("invalid_fields", "Команда содержит неизвестные поля", 422)
        if path == "/settings" and payload.get("enabled") is True:
            settings = cleaner.summary(principal)["settings"]
            if not settings["baseline_ready"] or settings["restore_hold"]:
                raise CleanerError("not_ready", "Включение доступно после сверки исходной базы и восстановления", 409)
        respond(202, saved_response(operation(),payload['request_id']))
    except CleanerError as exc:
        response={"code": exc.code, "error": str(exc)}
        request_id=payload.get('request_id') if isinstance(payload,dict) else None
        if (path in {'/manual-clean','/manual-batches'}
                and exc.code in {'manual_worker_unavailable','registry_upgrade_required','storage_rolled_back'}
                and isinstance(request_id,str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{7,119}',request_id)):
            response.update(request_id=request_id,definitively_not_accepted=True,retry_after_ms=1000)
        respond(exc.http_status, response)
    except (ValueError, TypeError, UnicodeError):
        respond(400, {"code": "invalid_request", "error": "Не удалось прочитать команду"})
    except (sqlite3.Error, OSError):
        respond(503, {"code": "storage_unavailable", "error": "Сохранённые данные временно недоступны"})


def proxy(handler, address, write_json):
    """Forward one unchanged command, never retry an uncertain POST."""
    connection=None
    try:
        length=int(handler.headers.get('Content-Length','0'))
        if length<0 or length>MAX_BATCH_BODY or handler.headers.get('Transfer-Encoding'):
            write_json(handler,HTTPStatus.BAD_REQUEST,dict(code='invalid_body'))
            return
        body=handler.rfile.read(length) if length else None
        headers={key:value for key,value in handler.headers.items()
                 if key.lower() not in {'connection','proxy-connection','transfer-encoding','upgrade'}}
        connection=http.client.HTTPConnection(address[0],address[1],timeout=3)
        connection.request(handler.command,handler.path,body=body,headers=headers)
        response=connection.getresponse()
        data=response.read(MAX_BATCH_BODY*16+1)
        if len(data)>MAX_BATCH_BODY*16: raise ValueError('cleaner response too large')
        handler.send_response(response.status)
        for key,value in response.getheaders():
            if key.lower() not in {'connection','transfer-encoding','content-length','server','date'}:
                handler.send_header(key,value)
        handler.send_header('Content-Length',str(len(data)));handler.end_headers()
        handler.wfile.write(data)
    except (OSError,http.client.HTTPException,ValueError):
        # No accepted:false marker: a command may already be durable. The UI
        # reads its original request ID after the service becomes available.
        write_json(handler,HTTPStatus.SERVICE_UNAVAILABLE,
                   dict(code='cleaner_service_unavailable',error='Служба чистки недоступна. Проверяем ту же команду.'),
                   extra_headers={'Cache-Control':'private, no-store'})
    finally:
        if connection: connection.close()
