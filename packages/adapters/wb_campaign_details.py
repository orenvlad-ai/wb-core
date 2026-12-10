"""WB Promotion campaign details. All amounts at this boundary are integer kopecks."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from urllib.parse import urlencode


V2 = "/api/advert/v2/adverts"
V3 = "/api/advert/v3/adverts"
PLACEMENTS = ("combined", "recommendations", "search")
Get = Callable[[str], Any]


class CampaignDetailsError(RuntimeError):
    """A campaign response cannot establish the requested facts."""


def campaign_details_version(version: str | None = None) -> str:
    value = os.environ.get("WB_CAMPAIGN_DETAILS_VERSION", "v2") if version is None else version
    if value not in {"v2", "v3"}:
        raise ValueError("WB_CAMPAIGN_DETAILS_VERSION must be v2 or v3")
    return value


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise CampaignDetailsError(message)


def _id(value: Any) -> bool:
    return type(value) is int and value > 0


def count_statuses(body: Any) -> dict[int, int]:
    _require(isinstance(body, Mapping) and isinstance(body.get("adverts"), list), "invalid campaign count")
    statuses: dict[int, int] = {}
    for group in body["adverts"]:
        _require(isinstance(group, Mapping) and isinstance(group.get("advert_list"), list), "invalid count group")
        status = group.get("status")
        members = group["advert_list"]
        _require(type(status) is int and type(group.get("type")) is int and
                 type(group.get("count")) is int and group["count"] == len(members), "invalid campaign group count")
        for member in members:
            key = member.get("advertId") if isinstance(member, Mapping) else None
            _require(_id(key) and key not in statuses, "invalid or duplicate ID in campaign count")
            statuses[key] = status
    _require(type(body.get("all")) is int and body["all"] == len(statuses), "incomplete campaign count")
    return statuses


def _normalize(ad: Mapping[str, Any]) -> dict[str, Any]:
    # Require positive evidence for each enabled placement. Disabled values have
    # no actionable price, even when WB returns a previous nonzero bid for one.
    settings = ad.get("settings")
    _require(isinstance(settings, Mapping) and type(ad.get("status")) is int and
             ad.get("currency") == "RUB", "invalid campaign settings, status or currency")
    _require(isinstance(settings.get("name"), str) and bool(settings["name"].strip()), "missing campaign name")
    payment = settings.get("paymentType")
    places = settings.get("placements")
    _require(payment in ("cpm", "cpc") and isinstance(places, list) and bool(places) and
             all(p in PLACEMENTS for p in places), "unknown payment or placement")
    enabled = set(places)
    _require(len(enabled) == len(places) and ("combined" not in enabled or len(enabled) == 1),
             "duplicate or ambiguous placement")
    raw_nms = ad.get("nms")
    _require(isinstance(raw_nms, list) and bool(raw_nms), "missing campaign SKU membership")
    nms: dict[int, dict[str, Any]] = {}
    for nm in raw_nms:
        nm_id = nm.get("nmId") if isinstance(nm, Mapping) else None
        _require(_id(nm_id) and nm_id not in nms, "invalid or duplicate campaign SKU")
        _require(isinstance(nm.get("bids"), list), "missing SKU bids")
        bids: dict[str, int] = {}
        for bid in nm["bids"]:
            place = bid.get("type") if isinstance(bid, Mapping) else None
            _require(place in PLACEMENTS and place not in bids, "invalid or duplicate bid placement")
            value = bid.get("value")
            _require(type(value) is int and value >= 0, "invalid bid in kopecks")
            bids[place] = value
        _require(enabled <= bids.keys(), "missing enabled bid")
        nms[nm_id] = {"nm_id": nm_id, "bids_kopecks": {p: bids[p] for p in sorted(enabled)}}
        if "subject" in nm:
            nms[nm_id]["subject"] = nm["subject"]
    result = {
        "id": ad["advertId"], "status": ad["status"], "currency": ad["currency"],
        "settings": {"name": settings.get("name"), "payment_type": payment,
                     "placements": {p: p in enabled for p in PLACEMENTS}},
        "bid_type": "unified" if "combined" in enabled else "manual",
        "nm_settings": [nms[k] for k in sorted(nms)], "timestamps": ad.get("timestamps", {}),
    }
    restrictions = ad.get("restrictions")
    if isinstance(restrictions, Mapping) and "canChangeNms" in restrictions:
        result["restrictions"] = {"can_change_nms": restrictions["canChangeNms"]}
    return result


def _v3_rows(body: Any, expected: set[int], seen: set[int]) -> tuple[list[dict], list[int]]:
    _require(isinstance(body, Mapping) and isinstance(body.get("adverts"), list), "missing adverts array")
    rows, invalid = [], []
    for ad in body["adverts"]:
        key = ad.get("advertId") if isinstance(ad, Mapping) else None
        _require(_id(key) and key in expected and key not in seen, "unexpected or duplicate campaign ID")
        seen.add(key)
        try:
            rows.append(_normalize(ad))
        except CampaignDetailsError:
            invalid.append(key)
    return rows, invalid


def read_campaign_batch(get: Get, version: str, ids: Sequence[int], *,
                        statuses: Sequence[int] | None = None, payment_type: str = "") -> dict:
    """Exact reads never broaden their scope. Missing IDs survive client-side filtering."""
    _require(0 < len(ids) <= 50 and all(_id(i) for i in ids) and len(set(ids)) == len(ids),
             "campaign details require 1..50 distinct positive IDs")
    csv = ",".join(map(str, ids))
    if version == "v2":
        params = {"ids": csv}
        if statuses:
            params["statuses"] = ",".join(map(str, statuses))
        if payment_type:
            params["payment_type"] = payment_type
        return get(V2 + "?" + urlencode(params))
    _require(version == "v3", "unknown campaign API version")
    body = get(V3 + "?" + urlencode({"advertIds": csv}))
    seen: set[int] = set()
    rows, invalid = _v3_rows(body, set(ids), seen)
    filtered = [ad for ad in rows if (not statuses or ad["status"] in statuses)
                and (not payment_type or ad["settings"]["payment_type"] == payment_type)]
    return {"adverts": filtered, "missing_ids": sorted(set(ids) - seen), "invalid_ids": invalid}


def read_campaign_list(get: Get, expected_statuses: Mapping[int, int], statuses: Sequence[int], *,
                       wait: Callable[[], None]) -> list[dict]:
    """A catalog is publishable only after the last page and a match against count."""
    _require(bool(statuses) and set(statuses) <= {4, 7, 9, 11}, "unsupported v3 list statuses")
    expected = {i for i, status in expected_statuses.items() if status in statuses}
    params: dict[str, Any] = {"statuses": ",".join(map(str, statuses)), "limit": 50}
    seen: set[int] = set()
    cursors: set[str] = set()
    rows: list[dict] = []
    invalid_ids: list[int] = []
    while True:
        body = get(V3 + "?" + urlencode(params))
        page, invalid = _v3_rows(body, expected, seen)
        invalid_ids.extend(invalid)
        _require(all(ad["status"] == expected_statuses[ad["id"]] for ad in page), "campaign status changed during list")
        rows.extend(page)
        cursor = body.get("next")
        _require(isinstance(cursor, str), "missing v3 pagination cursor")
        if not cursor:
            break
        _require(cursor not in cursors and len(cursors) < 10000, "repeated or excessive campaign cursor")
        cursors.add(cursor)
        params["next"] = cursor
        wait()
    _require(seen == expected, f"incomplete v3 campaign list, missing IDs {sorted(expected - seen)}")
    for offset in range(0, len(invalid_ids), 50):
        # A listed ID with ambiguous fields sometimes has valid exact details.
        batch = invalid_ids[offset:offset + 50]
        wait()
        first = read_campaign_batch(get, "v3", batch)
        wait()
        exact = confirmed_rows(first, read_campaign_batch(get, "v3", batch))
        _require(len(exact["adverts"]) == len(batch) and all(
            ad["status"] == expected_statuses[ad["id"]] for ad in exact["adverts"]
        ), f"unconfirmed v3 campaign details for IDs {batch}")
        rows.extend(exact["adverts"])
    return rows


def confirmed_rows(first: Mapping, second: Mapping) -> dict:
    """Keep only exact campaigns with the same membership, settings and enabled bids on both reads."""
    by_id = {ad["id"]: ad for ad in first["adverts"]}
    stable = [ad for ad in second["adverts"] if ad == by_id.get(ad["id"])]
    changed = (set(by_id) | {ad["id"] for ad in second["adverts"]}) - {ad["id"] for ad in stable}
    first_missing, second_missing = set(first["missing_ids"]), set(second["missing_ids"])
    changed.update(first_missing ^ second_missing)
    return {"adverts": stable,
            "missing_ids": sorted(first_missing & second_missing),
            "invalid_ids": sorted(set(first["invalid_ids"]) | set(second["invalid_ids"]) | changed)}
