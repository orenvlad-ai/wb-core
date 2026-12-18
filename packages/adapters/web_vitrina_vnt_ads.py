"""Read-only, bounded WB promotion v4 source. No campaign write or catalog inference."""
from collections import defaultdict
from datetime import date, datetime, timedelta
import json
import math
from time import monotonic
from urllib import request, parse
from zoneinfo import ZoneInfo

from packages.adapters.wb_campaign_details import count_statuses, V3
from packages.contracts.ads_daily_report import checked_ads_count

FULLSTATS = "/api/advert/v4/fullstats"
COUNT = "/adv/v1/promotion/count"
MOSCOW = ZoneInfo("Europe/Moscow")


def _positive(value):
    if type(value) is not int or value <= 0:
        raise ValueError("vnt_identifier")
    return value


def count(value):
    if type(value) not in (float, int) or not math.isfinite(value) or value < 0 or int(value) != value:
        raise ValueError("vnt_count")
    return checked_ads_count(value)


def _stamp(value):
    t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError("vnt_timezone")
    return t.astimezone(MOSCOW).date().isoformat()


def _batches(keys):
    for pos in range(0, len(keys), 50):
        yield keys[pos:pos+50]


def campaign_window(get):
    """V3 detail supplies payment model only. Placement and SKU come from the actual dated v4 row."""
    statuses = count_statuses(get(COUNT))
    keys = sorted(i for i, state in statuses.items() if state in (7, 9, 11))
    if not keys or len(keys) > 5000 or set(statuses.values()) - {-1, 4, 7, 8, 9, 11}:
        raise ValueError("vnt_roster")
    roster = {}
    for batch in _batches(keys):
        body = get(V3, advertIds=",".join(map(str, batch)))
        if not isinstance(body["adverts"], list) or body.get("next"):
            raise ValueError("vnt_detail_page")
        for item in body["adverts"]:
            key = _positive(item["advertId"])
            if key not in batch or key in roster or item["status"] != statuses[key]:
                raise ValueError("vnt_detail_identity")
            model = item["settings"]["paymentType"]
            if model not in ("cpm", "cpc"):
                raise ValueError("vnt_model")
            times = item["timestamps"]
            created = _stamp(times["created"])
            ended = _stamp(times["ended"]) if item["status"] == 7 and times.get("ended") else None
            if ended and ended < created:
                raise ValueError("vnt_campaign_time")
            roster[key] = (model, created, ended)
        for key in set(batch) - roster.keys():
            # WB omits some very old finished campaigns. Still request their
            # dated statistics, never assign them a payment model by default.
            if statuses[key] != 7:
                raise ValueError("vnt_campaign_unresolved")
            roster[key] = (None, "", None)
    return roster


def windows(days):
    """Newest first, no holes filled with neighbouring dates."""
    remaining = sorted(set(days))
    while remaining:
        end = remaining.pop()
        start = end
        for _ in range(30):
            if not remaining or date.fromisoformat(remaining[-1]) != date.fromisoformat(start) - timedelta(days=1):
                break
            start = remaining.pop()
        yield start, end


def observe(get, roster, start, end):
    """Fully validate a range before handing any day to the publisher."""
    width = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
    if not 1 <= width <= 31:
        raise ValueError("vnt_period")
    campaigns = sorted(i for i, (model, created, ended) in roster.items()
                       if model != "cpc" and created <= end and (not ended or ended >= start))
    result = defaultdict(dict)
    for batch in _batches(campaigns):
        payload = get(FULLSTATS, advertIds=",".join(map(str, batch)), beginDate=start, endDate=end)
        if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list) or payload.get("next"):
            raise ValueError("vnt_response")
        seen = set()
        for row in payload["rows"]:
            day = row["date"]
            campaign, nm = _positive(row["advertId"]), _positive(row["nmId"])
            placement, conversion = row["placement"], row["conversionType"]
            identity = day, campaign, nm, placement, conversion
            if (campaign not in batch or date.fromisoformat(day).isoformat() != day or not start <= day <= end
                    or identity in seen or conversion not in {"direct", "multicard", "associated"}
                    or not isinstance(placement, str) or not placement):
                raise ValueError("vnt_row_identity")
            seen.add(identity)
            if placement != "search" or conversion != "direct":
                continue
            if roster[campaign][0] != "cpm":
                raise ValueError("vnt_search_model_unverified")
            result[day].setdefault(str(nm), {})[str(campaign)] = [count(row["orders"]), count(row["views"])]
    return dict(result)


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class PromotionReader:
    def __init__(self, token, wait):
        self._token = token
        self.wait = wait
        self.next_call = {}
        self.opener = request.build_opener(NoRedirect)

    def get(self, path, **params):
        if path not in (FULLSTATS, V3, COUNT):
            raise ValueError("vnt_path")
        self.wait(max(0, self.next_call.get(path, 0) - monotonic()))
        url = "https://advert-api.wildberries.ru" + path
        if params:
            url += "?" + parse.urlencode(params)
        req = request.Request(url, headers={"Authorization": self._token})
        self.next_call[path] = monotonic() + (21 if path == FULLSTATS else 1)
        with self.opener.open(req, timeout=20) as response:
            if response.status != 200:
                raise ValueError("vnt_http")
            raw = response.read(32 * 1024**2 + 1)
            if len(raw) > 32 * 1024**2:
                raise ValueError("vnt_response_limit")
            return json.loads(raw)
