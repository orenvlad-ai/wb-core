"""Authenticated, bounded, local queue API; no collector or browser imports."""
from http import HTTPStatus
import json
import os
from pathlib import Path
import re
import sqlite3
from uuid import UUID

from packages.application.bidder_monitor import BidderError, MonitorStore, pickups

PREFIX = "/v1/sheet-vitrina-v1/ads/bidder"


def handles(path):
    return path == PREFIX or path.startswith(PREFIX + "/")


def dispatch(handler, parsed, *, user, same_origin, write_json):
    def respond(status, value):
        write_json(handler, HTTPStatus(status), value, extra_headers={"Cache-Control": "private, no-store"})
    try:
        if not user:
            raise BidderError("Для Bidder нужен доступ к разделу рекламы", 403)
        path = parsed.path[len(PREFIX):]
        if parsed.query:
            raise BidderError("Параметры в URL не поддерживаются")
        if path == "/pickups" and handler.command == "GET":
            respond(200, {"pickups": pickups()})
            return
        directory = os.environ.get("BIDDER_STATE_DIR", "")
        if not directory or not Path(directory).is_absolute():
            raise BidderError("Хранилище отдельного исполнителя Bidder не подключено", 503)
        store = MonitorStore(directory)
        if handler.command == "GET" and path == "/skus":
            respond(200, store.sku_options())
            return
        if handler.command == "GET" and path == "/latest":
            respond(200, store.status())
            return
        match = re.fullmatch(r"/runs/([0-9a-f-]{36})(/progress)?", path)
        if handler.command == "GET" and match:
            respond(200, store.progress(match[1]) if match[2] else store.status(match[1]))
            return
        if path != "/runs" or handler.command != "POST":
            raise BidderError("Метод или адрес Bidder не поддерживается", 404)
        headers = handler.headers
        if (not headers.get("Origin") or headers["Origin"] != same_origin
                or headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"
                or headers.get("X-WB-Bidder") != "1"
                or headers.get_content_type() != "application/json"):
            raise BidderError("Не удалось подтвердить источник запуска", 403)
        length = int(headers.get("Content-Length") or 0)
        if not (0 < length <= 4096) or headers.get("Transfer-Encoding"):
            raise BidderError("Некорректный размер запроса", 413)
        data = json.loads(handler.rfile.read(length))
        if not isinstance(data, dict) or set(data) not in ({"id", "pickups", "coverage"}, {"id", "pickups", "coverage", "skus"}, {"id", "pickups", "coverage", "skus", "catalog_version"}):
            raise BidderError("Проверьте параметры замера")
        if not isinstance(data["id"], str) or str(UUID(data["id"])) != data["id"]:
            raise BidderError("Некорректный номер запуска")
        selection = {key: data[key] for key in ("skus", "catalog_version") if key in data}
        run_id = store.submit(data["id"], user["username"], data["pickups"], data["coverage"], **selection)
        respond(202, store.status(run_id))
    except BidderError as exc:
        respond(exc.status, {"error": str(exc)})
    except (ValueError, TypeError):
        respond(400, {"error": "Некорректные параметры замера"})
    except (OSError, sqlite3.Error):
        respond(503, {"error": "Хранилище Bidder временно недоступно"})
