"""Preserve SKU report precision and validate cumulative review histograms."""
from datetime import date, timedelta
from decimal import Decimal
import math

from packages.contracts.card_rating import CardRatingEnvelope, CardRatingItem, CardRatingSnapshot
from packages.application.sheet_vitrina_v1_card_rating import normalize_request_period

STAR_FIELDS = ("oneStar", "twoStar", "threeStar", "fourStar", "fiveStar")


def _mapping(value):
    return value if isinstance(value, dict) else vars(value) if hasattr(value, "__dict__") else {}


def validated_report_histogram(data, *, field="total"):
    """Read lifetime counts only, requiring the report's explicit matching total."""
    counts = _mapping(_mapping(data).get("feedbackIncrease"))
    stars = [_mapping(counts.get(key)).get(field) for key in STAR_FIELDS]
    total = counts.get(field)
    if (field not in {"total", "current"} or type(total) is not int or (field == "total" and total < 0)
            or any(type(value) is not int or (field == "total" and value < 0) for value in stars)
            or sum(stars) != total):
        return None
    return tuple(stars)


def normalize_rating_star_groups(groups):
    """Normalize persisted namespaces without accepting corrupt/overlapping scopes."""
    result, seen = {}, set()
    for group, raw in _mapping(groups).items():
        item = _mapping(raw)
        ids, stars = item.get("nm_ids"), item.get("stars")
        if (not isinstance(group, str) or not group or not isinstance(ids, (list, tuple))
                or not ids or any(type(nm_id) is not int or nm_id <= 0 for nm_id in ids)
                or len(ids) != len(set(ids)) or seen.intersection(ids)
                or not isinstance(stars, (list, tuple)) or len(stars) != 5
                or any(type(value) is not int or value < 0 for value in stars)):
            return {}
        result[group] = {"nm_ids": sorted(ids), "stars": list(stars)}
        seen.update(ids)
    return result


def fold_rating_star_groups(groups, nm_ids, *, group_name=None):
    """Fold whole proven scopes only; a filtered portion has no per-SKU counts."""
    groups = normalize_rating_star_groups(groups)
    wanted = set(nm_ids)
    selected = [item for key, item in groups.items()
                if (group_name is None or key == group_name) and set(item["nm_ids"]).issubset(wanted)]
    if not wanted or set(nm_id for item in selected for nm_id in item["nm_ids"]) != wanted:
        return None
    return tuple(sum(item["stars"][i] for item in selected) for i in range(5))


def rating_from_stars(stars):
    if (not isinstance(stars, (list, tuple)) or len(stars) != 5
            or any(type(count) is not int or count < 0 for count in stars) or not sum(stars)):
        return None
    return sum((i + 1) * count for i, count in enumerate(stars)) / sum(stars)


def _collect_star_groups(payload, request):
    expected = request.nm_ids_by_group
    if expected is None:
        expected = {"__requested__": sorted(set(request.nm_ids))}
    result = {}
    batches = payload.get("rating_star_batches")
    if not isinstance(batches, list):
        return result
    response_items = {item["nmId"]: item for item in payload["data"]["items"]}
    # All batches in a group must be disjoint, complete and reconciled. A
    # missing group never turns into a zero and never contributes a partial.
    for group, roster in expected.items():
        members, total, valid = set(), [0] * 5, True
        for batch in batches:
            if batch.get("group") != group:
                continue
            ids = batch.get("nm_ids")
            response_ids = batch.get("response_nm_ids")
            stars = validated_report_histogram(batch)
            current = validated_report_histogram(batch, field="current")
            if (not isinstance(ids, list) or not ids or len(ids) > 50
                    or any(type(nm_id) is not int for nm_id in ids)
                    or len(ids) != len(set(ids)) or members.intersection(ids)
                    or not isinstance(response_ids, list) or len(response_ids) != len(set(response_ids))
                    or not set(response_ids).issubset(ids) or stars is None or current is None):
                valid = False
                break
            item_vectors = [[_mapping(response_items.get(nm_id, {}).get(key)).get("current")
                             for key in STAR_FIELDS] for nm_id in response_ids]
            # WB may omit cards without activity while retaining their lifetime
            # votes in the request-scoped summary. Verify every returned signed
            # activity vector and reconcile it to the explicit report summary.
            if (any(type(value) is not int for vector in item_vectors for value in vector)
                    or tuple(sum(vector[i] for vector in item_vectors) for i in range(5)) != current):
                valid = False
                break
            members.update(ids)
            total = [a + b for a, b in zip(total, stars)]
        if valid and members and members == set(roster):
            result[group] = {"nm_ids": sorted(members), "stars": total}
    return normalize_rating_star_groups(result)


class CardRatingBlock:
    def __init__(self, source):
        self.source = source

    def execute(self, request):
        payload = self.source.fetch(request)
        items = []
        requested = set(request.nm_ids)
        seen = set()
        for item in payload["data"]["items"]:
            nm_id = item["nmId"]
            if type(nm_id) is not int or nm_id not in requested or nm_id in seen:
                raise ValueError("unexpected or duplicate item-rating nmId")
            seen.add(nm_id)
            rating = item.get("feedbackRating") or {}
            raw = rating.get("current")
            value = None
            raw_text = None
            if raw is not None:
                if isinstance(raw, bool) or not isinstance(raw, (int, float, Decimal)):
                    raise ValueError("feedbackRating.current must be numeric or null")
                number = float(raw)
                if not math.isfinite(number) or not 0 <= number <= 5:
                    raise ValueError("feedbackRating.current must be finite within 0..5")
                raw_text = str(raw)
                # Zero means no usable rating in this report, even for rated cards.
                value = number if number > 0 else None
            items.append(CardRatingItem(nm_id, value, raw_text, payload["observed_at"]))
        available = {item.nm_id for item in items if item.card_rating is not None}
        period = normalize_request_period(payload.get("request_period"))
        report_end = payload.get("rating_report_end")
        expected_end = (date.fromisoformat(request.snapshot_date) - timedelta(days=1)).isoformat()
        star_groups = _collect_star_groups(payload, request) if report_end == expected_end and period and period["end"] == report_end else {}
        seller, reason = (seller_rating(payload["seller_ratings"]) if "seller_ratings" in payload else (None, "legacy"))
        return CardRatingEnvelope(CardRatingSnapshot(
            kind="success", snapshot_date=payload["snapshot_date"], items=items,
            requested_count=len(requested), covered_count=len(available),
            missing_nm_ids=sorted(requested - available), observed_at=payload["observed_at"],
            request_period=period,
            request_period_policy=payload.get("request_period_policy"),
            source_endpoint=payload.get("source_endpoint"), source_field=payload.get("source_field"),
            seller_rating=seller,
            seller_rating_reason=reason,
            rating_star_groups=star_groups,
            rating_report_end=report_end if report_end == expected_end and period and period["end"] == report_end else None,
            rating_requested_groups={group: sorted(ids) for group, ids in
                                     (request.nm_ids_by_group or {"__requested__": sorted(requested)}).items()},
        ))


def seller_rating(observations):
    """Seller rating is repeated per page, never a mean over groups."""
    if not observations or any(type(x) not in (int, float, Decimal) or not math.isfinite(x) or not 0 < x <= 5 for x in observations):
        return None, "seller_rating_missing"
    if len(set(observations)) != 1:
        return None, "seller_rating_conflict"
    return float(observations[0]), ""
