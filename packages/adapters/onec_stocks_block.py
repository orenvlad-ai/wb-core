"""Offline reader for archived 1C fixtures. No runtime transport."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping, Protocol

from packages.contracts.onec_stocks_block import OnecStocksRequest


class OnecStocksSource(Protocol):
    """Source interface for raw 1C stocks payloads."""

    def fetch(self, request: OnecStocksRequest) -> Mapping[str, Any]:
        raise NotImplementedError("adapter skeleton only")


class ArtifactBackedOnecStocksSource:
    """Local fixture-backed source for parser and normalization smokes."""

    def __init__(self, artifacts_root: Path) -> None:
        self._artifacts_root = artifacts_root

    def fetch(self, request: OnecStocksRequest) -> Mapping[str, Any]:
        path = self._resolve_source_path(request.scenario)
        return json.loads(path.read_text(encoding="utf-8"))

    def _resolve_source_path(self, scenario: str) -> Path:
        if scenario == "success":
            return self._artifacts_root / "source" / "success__stocks_wb__fixture.json"
        raise ValueError(f"unsupported scenario: {scenario}")
