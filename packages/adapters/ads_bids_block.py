"""Адаптерная граница блока ads bids."""

import json
from datetime import datetime, timezone
import time
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence
from urllib import error, request as urllib_request

from packages.adapters.official_api_runtime import DEFAULT_WB_API_TOKEN_ENV, load_runtime_config
from packages.adapters.wb_campaign_details import (
    CampaignDetailsError, campaign_details_version, count_statuses, read_campaign_batch, read_campaign_list,
)
from packages.contracts.ads_bids_block import AdsBidsRequest


class AdsBidsSource(Protocol):
    """Источник snapshot-данных для application-слоя."""

    def fetch(self, request: AdsBidsRequest) -> Mapping[str, Any]:
        raise NotImplementedError("adapter skeleton only")


class ArtifactBackedAdsBidsSource:
    """Локальный adapter, читающий legacy artifacts вместо сети."""

    def __init__(self, artifacts_root: Path) -> None:
        self._artifacts_root = artifacts_root

    def fetch(self, request: AdsBidsRequest) -> Mapping[str, Any]:
        path = self._resolve_legacy_path(request.scenario)
        return json.loads(path.read_text(encoding="utf-8"))

    def _resolve_legacy_path(self, scenario: str) -> Path:
        if scenario == "normal":
            return self._artifacts_root / "legacy" / "normal__template__legacy__fixture.json"
        if scenario == "empty":
            return self._artifacts_root / "legacy" / "empty__template__legacy__fixture.json"
        raise ValueError(f"unsupported scenario: {scenario}")


class HttpBackedAdsBidsSource:
    """Минимальный HTTP adapter к official promotion bids endpoints."""

    def __init__(
        self,
        base_url: str = "https://advert-api.wildberries.ru",
        token_env_var: str = DEFAULT_WB_API_TOKEN_ENV,
        base_url_env_var: str = "WB_ADVERT_API_BASE_URL",
        timeout_seconds: float = 30.0,
        max_ids_per_request: int = 50,
        batch_sleep_seconds: float = 22.0,
    ) -> None:
        self.campaign_version = campaign_details_version()
        self._default_base_url = base_url.rstrip("/")
        self._token_env_var = token_env_var
        self._base_url_env_var = base_url_env_var
        self._default_timeout_seconds = timeout_seconds
        self._max_ids_per_request = max_ids_per_request
        self._batch_sleep_seconds = batch_sleep_seconds

    def fetch(self, request: AdsBidsRequest) -> Mapping[str, Any]:
        runtime = load_runtime_config(
            token_env_var=self._token_env_var,
            default_base_url=self._default_base_url,
            base_url_env_var=self._base_url_env_var,
            default_timeout_seconds=self._default_timeout_seconds,
        )
        from packages.adapters import search_campaign_observation as observation
        started = observation.campaign_start()
        count_payload = self._get_json(
            url=f"{runtime.base_url}/adv/v1/promotion/count",
            token=runtime.token,
            timeout_seconds=runtime.timeout_seconds,
        )

        def get(path: str) -> Mapping[str, Any]:
            return self._get_json(url=runtime.base_url + path, token=runtime.token,
                                  timeout_seconds=runtime.timeout_seconds)

        if self.campaign_version == "v3":
            adverts = read_campaign_list(get, count_statuses(count_payload), [9],
                                         wait=lambda: time.sleep(self._batch_sleep_seconds))
        else:
            adverts = []
            ids = self._extract_advert_ids(count_payload)
            size = max(1, min(self._max_ids_per_request, 50))
            for offset in range(0, len(ids), size):
                if offset:
                    time.sleep(self._batch_sleep_seconds)
                page = read_campaign_batch(get, "v2", ids[offset:offset + size], statuses=[9])
                observation.check_page(page, ids[offset:offset + size])
                if isinstance(page.get("adverts"), list):
                    adverts.extend(page["adverts"])
        observed = datetime.now(timezone.utc).isoformat()
        rows = self._raw_rows(adverts, snapshot_date=request.snapshot_date, nm_ids=request.nm_ids,
                              fetched_at=observed)
        try:
            # Validate the entire campaign first, then project the requested SKU.
            # Other products still participate in the independent full scan below.
            members = sorted(observation.search_members(count_payload, adverts).intersection(request.nm_ids))
        except (KeyError, AttributeError, ValueError, TypeError, CampaignDetailsError):
            members = None
        search = {(r["advertId"], r["nmId"]) for r in rows
                  if r["placement"] == "search" and r["bid_kopecks"] > 0}
        expected = {(ad["id"], nm["nm_id"]) for ad in adverts
                    if ad["settings"]["placements"].get("search") or ad["settings"]["placements"].get("combined")
                    for nm in ad["nm_settings"] if nm["nm_id"] in request.nm_ids} if members is not None else None
        observation.campaigns(runtime.token, request.snapshot_date, self.campaign_version,
                              count_payload, adverts, started)
        return {
            "snapshot_date": request.snapshot_date,
            "requested_nm_ids": request.nm_ids,
            "observation": {"source_observed_at": observed, "requested_nm_ids": request.nm_ids,
                            "campaign_roster_complete": members is not None and expected == search,
                            "active_search_nm_ids": members, "search_pairs": sorted(map(list, search))},
            "data": {
                "rows": rows,
            },
        }

    def _raw_rows(self, adverts: Sequence[Mapping[str, Any]], *, snapshot_date: str, nm_ids: list[int], fetched_at=None) -> list[Mapping[str, Any]]:
        wanted = set(nm_ids)
        fetched_at = fetched_at or datetime.now(timezone.utc).isoformat()
        rows: list[Mapping[str, Any]] = []
        for advert in adverts:
            advert_id = advert.get("id") or advert.get("advertId")
            if not isinstance(advert_id, int):
                continue
            bid_type = str(advert.get("bid_type") or "")
            placements = advert.get("settings", {}).get("placements") or {}
            allow_search = placements.get("search") is not False
            allow_reco = placements.get("recommendations") is not False
            nm_settings = advert.get("nm_settings")
            if not isinstance(nm_settings, list):
                continue

            for nm_setting in nm_settings:
                nm_id = nm_setting.get("nm_id")
                if not isinstance(nm_id, int) or nm_id not in wanted:
                    continue

                bids_kopecks = nm_setting.get("bids_kopecks")
                if not isinstance(bids_kopecks, Mapping):
                    bids = nm_setting.get("bids")
                    if isinstance(bids, Mapping):
                        bids_kopecks = {
                            "search": float(bids.get("search", 0)) * 100,
                            "recommendations": float(bids.get("recommendations", 0)) * 100,
                        }
                    else:
                        bids_kopecks = {}

                unified = self.campaign_version == "v3" and placements.get("combined") is True
                if unified:
                    # This legacy two-column snapshot displays the unified price in both zones.
                    bid = bids_kopecks["combined"]
                    bids_kopecks = {"search": bid, "recommendations": bid}
                if (allow_search or unified) and bids_kopecks.get("search") is not None:
                    rows.append(
                        {
                            "fetched_at": fetched_at,
                            "snapshot_date": snapshot_date,
                            "nmId": nm_id,
                            "advertId": advert_id,
                            "bid_type": bid_type,
                            "placement": "search",
                            "bid_kopecks": float(bids_kopecks["search"]),
                        }
                    )
                if (allow_reco or unified) and bids_kopecks.get("recommendations") is not None:
                    rows.append(
                        {
                            "fetched_at": fetched_at,
                            "snapshot_date": snapshot_date,
                            "nmId": nm_id,
                            "advertId": advert_id,
                            "bid_type": bid_type,
                            "placement": "recommendations",
                            "bid_kopecks": float(bids_kopecks["recommendations"]),
                        }
                    )

        return rows

    def _get_json(self, *, url: str, token: str, timeout_seconds: float) -> Mapping[str, Any]:
        req = urllib_request.Request(url=url, headers={"Authorization": token}, method="GET")
        try:
            with urllib_request.urlopen(req, timeout=timeout_seconds) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except error.HTTPError as exc:
            body = exc.read().decode("utf-8")
            raise RuntimeError(
                f"official ads bids request failed with status {exc.code}: {body}"
            ) from exc
        except error.URLError as exc:
            raise RuntimeError(f"official ads bids request transport failed: {exc}") from exc

        if not isinstance(payload, Mapping):
            raise RuntimeError("official ads bids request returned non-object payload")
        return payload

    def _extract_advert_ids(self, root: Mapping[str, Any]) -> list[int]:
        ids: set[int] = set()

        def push(value: Any) -> None:
            if isinstance(value, int) and value > 0:
                ids.add(value)

        def walk(node: Any, depth: int) -> None:
            if depth > 6 or node is None:
                return
            if isinstance(node, list):
                for item in node:
                    walk(item, depth + 1)
                return
            if isinstance(node, Mapping):
                for key in ("advertId", "advert_id", "id"):
                    push(node.get(key))
                for value in node.values():
                    walk(value, depth + 1)

        adverts = root.get("adverts")
        if adverts is not None:
            walk(adverts, 0)
        walk(root, 0)
        return sorted(ids)
