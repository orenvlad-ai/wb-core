#!/usr/bin/env python3
"""Fail-closed continuation for a proven post-merge deploy tail.

The shared tail runner never merges or copies code. PR1623's separate exact
pre-sync lane may invoke the original canonical deploy once only after proving
that its original storage preflight refused before owner start and code sync.
One exact predependency failure may
restore only missing locked npm modules; it never repeats OS/Python/browser
installation. One exact buyer-Chrome initial reserve refusal may skip the already
verified installed browser and reuse the unchanged dependency closure. Its storage tail never restarts services; one exact b9 case resumes the canonical
post-dependency activation stages only after strict receipt, prestate, and
phase evidence.  Recovery code may be newer only when intervening commits are
classified repo-only by the current trusted check map.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import textwrap
import zipfile
from collections.abc import Mapping
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Workflow execution and the evidence modules must use the same RecoveryError
# class when an existing claim can only be resolved by readback.
if __name__ == "__main__":
    from ci.post_merge_release_recovery import main
    raise SystemExit(main())

from apps import github_release_runner as release  # noqa: E402
from ci.loopback_listener_proof import remote_source  # noqa: E402
from ci.select_checks import build_plan_from_paths, canonical_bytes, git_file_exists  # noqa: E402


REPOSITORY = "orenvlad-ai/wb-core"
RELEASE_WORKFLOW = "Release Runner"
RELEASE_WORKFLOW_PATH = ".github/workflows/release-runner.yml"
RECOVERY_SCHEMA = "wb-core.post-merge-release-recovery/v1"
CLAIM_MARKER = "wb-core-release-recovery-claim"
RECEIPT_MARKER = "wb-core-release-recovery-receipt"
TARGET_FILE = ROOT / "artifacts/registry_upload_http_entrypoint/input/hosted_runtime_target__europe_api.json"
RUNTIME_GUARD_PATHS = (
    "apps/registry_upload_http_entrypoint_hosted_runtime.py",
    "apps/change_registry_observer.py",
    "artifacts/registry_upload_http_entrypoint/input/hosted_runtime_target__europe_api.json",
    "artifacts/registry_upload_http_entrypoint/root_storage_policy_v1.json",
)
FINANCE_FLAGS = (
    "FINANCE_LIQUIDITY_ENABLED",
    "FINANCE_LIQUIDITY_READ_ENABLED",
    "FINANCE_LIQUIDITY_WRITE_ENABLED",
)
FINANCE_READONLY_ENV = "/etc/wb-core-finance-pilot-wbc0033-readonly.env"
FINANCE_READONLY_DROPIN = (
    "/etc/systemd/system/wb-core-finance-liquidity-pilot.service.d/99-wbc0033-readonly.conf"
)
FINANCE_READONLY_ENV_SHA256 = "c764d040dfe1cb9fd2d234ba692378af0c04c4cecfcf1981b415ce7221072d0a"
FINANCE_READONLY_DROPIN_SHA256 = "cab631429bc23e80d3dbc25a2eb4d6102fb7383db42f97e7ab4c07971a4701e6"
REMOTE_DIAGNOSTIC_SCHEMA = "wb-core.release-recovery-remote-diagnostic/v1"
REMOTE_DIAGNOSTIC_STAGES = frozenset(
    {"metadata", "services", "health", "process-env", "pilot-env", "finance", "nginx", "ss"}
)
EXPECTED_SELECTIVE_RUN_ID = 35779532714
EXPECTED_SELECTIVE_ORIGINAL_BASE_SHA = "e5b62aae8ed1a709253d62cf4ff556720414f714"
EXPECTED_SELECTIVE_PREVIOUS_DEPLOYED_SHA = "ae2d7f2f309cc84f0d5b1b9bb9b7be3161bec329"
EXPECTED_SELECTIVE_GATE_RUN_ID = 35779448242
EXPECTED_SELECTIVE_HEAD_SHA = "2aee46a3967e0ae1deaae2ed152d496dff9644c3"
EXPECTED_SELECTIVE_MERGE_SHA = "b9b709805b9eb1da9d417f3b8028dd22e4ccb1d6"
EXPECTED_ACTIVATION_RELEASE_RUN_ID = 36437349246
EXPECTED_ACTIVATION_GATE_RUN_ID = 36436062816
EXPECTED_ACTIVATION_PR = 1341
EXPECTED_ACTIVATION_MERGE_SHA = "7a9196e8af0d2113db7e42f0f4291fc2bc2c528c"

# Exact final cleaner probe failed after activation had already skipped under pause.
CLEANER_RELEASE_RUN_ID = 39635174275
CLEANER_BOUNDED_LISTENER_RUN_ID = 45429927905
PR1628_CLEANER_RELEASE_RUN_ID = 45604611131
PR1639_CLEANER_RELEASE_RUN_ID = 45890843119
PR1651_CLEANER_RELEASE_RUN_ID = 46451169205
PR1660_CLEANER_RELEASE_RUN_ID = 46675851230
PR1662_CLEANER_RELEASE_RUN_ID = 46820628028
PR1681_CLEANER_RELEASE_RUN_ID = 47629450094
PR1684_CLEANER_RELEASE_RUN_ID = 47638073254
PR1688_CLEANER_RELEASE_RUN_ID = 48058501933
PR1687_CLEANER_RELEASE_RUN_ID = 48067919716
CLEANER_PROFILE = {
    "pull_request": 1486, "gate_run_id": 39630567883,
    "base_sha": "bde0f6cd47277ae3f44e3ea44b0b29f5629c1fb6",
    "head_sha": "a8c1f43d2848686f9cfa750790f9ee7c03c67a23",
    "merge_sha": "3689f51ede065489120f0d199115bfb309490d9a",
    "operation_id": "release-v3-25425fa6463f2f9f279c3b123cae971b",
}

PR1701_RUN = 48412870508
PR1692_RUN = 48168828685
CLEANER_PROFILES = {
    PR1692_RUN: {
        "pull_request": 1692, "gate_run_id": 48156686880,
        "base_sha": "13c3436c951f3d9c2b59fc9ffad2c61b26e1195e",
        "head_sha": "9db615a797110816ffaed7f118ee320b961a373d",
        "merge_sha": "bc8e625010b9669863e0b0abe6d37b209f0673df",
        "operation_id": "release-v3-b496fab98d7c5fee3f5fc7c6698d8794",
    },
    CLEANER_RELEASE_RUN_ID: CLEANER_PROFILE,
    40563653934: {
        "pull_request": 1501, "gate_run_id": 40560748870,
        "base_sha": "b94a6e6b1243b86a8a98453fcaaddf68a96648ac",
        "head_sha": "35034b036cd313ada80ab39deceaeb7d559d8bbe",
        "merge_sha": "ecf9c14c76bb6955e77850572a2af0cda13a83fc",
        "operation_id": "release-v3-3eae790579e0668cb2bd24acabf05bc7",
    },
    40885416921: {
        "pull_request": 1505, "gate_run_id": 40878949065,
        "base_sha": "7b22b5ef2d70b2bf21d702c97a7cbed8b2ac6c30",
        "head_sha": "b2f7062e9db9c25aac5406c1ea94d25862cb9225",
        "merge_sha": "597eafe8f50bbfbe5c38533006dbfde1361cc867",
        "operation_id": "release-v3-4b74569e32b7a8fbaaa36d1c03c69106",
    },
    CLEANER_BOUNDED_LISTENER_RUN_ID: {
        "pull_request": 1621, "gate_run_id": 45425668063,
        "base_sha": "62ef453c55f2faddc86c0661960d350084b9fbfd",
        "head_sha": "7cca15e72938a5c98a12c7089f86c0984a432173",
        "merge_sha": "336345e6c9b08f6c2741523aa066f93c485a2f6e",
        "operation_id": "release-v3-ef96969c1f11e80a3b8c784cbb1cc0e2",
    },
    PR1628_CLEANER_RELEASE_RUN_ID: {
        "pull_request": 1628, "gate_run_id": 45602270422,
        "base_sha": "31d1e0e45baff14083e55e7385d4911e024e3541",
        "head_sha": "3582976572c418919926946001628d008f359765",
        "merge_sha": "c46787a111c5b26a4f6428695eed9eb03afe1222",
        "operation_id": "release-v3-305323744b7ecac2ba7f77b192c06194",
    },
    PR1639_CLEANER_RELEASE_RUN_ID: {
        "pull_request": 1639, "gate_run_id": 45883256251,
        "base_sha": "dfd82e9c7403df947857c1ce18910ad058afe0f2",
        "head_sha": "7547039024d7155be47857e835093577e6de204b",
        "merge_sha": "fea41398877c6d9d0bf963c13c2a8b8482acc0ae",
        "operation_id": "release-v3-2b2f73f250d0f7d85617893111ce9c19",
    },
    PR1651_CLEANER_RELEASE_RUN_ID: {
        "pull_request": 1651, "gate_run_id": 46428474303,
        "base_sha": "0bd977044e3283710aaeb404c54b9c9e6c17687b",
        "head_sha": "553cd90521a9727b5ff64fe914aa0ee6a5caa7fe",
        "merge_sha": "ac0739edb953c82c9df244e2d44e97ca49cd5f81",
        "operation_id": "release-v3-a8e6bf48873f9ba255cae8b0f09c0eca",
    },
    PR1660_CLEANER_RELEASE_RUN_ID: {
        "pull_request": 1660, "gate_run_id": 46671851291,
        "base_sha": "e4d37dd5a2073fa315f009e3c82a4da73376438d",
        "head_sha": "c9db6d07266e5f8de0ecd43a33d839560cee6a53",
        "merge_sha": "0670450e9db15b26c6902214905c47a9df8bced4",
        "operation_id": "release-v3-0670d75d6026b9f2a5a0f03072bcb904",
    },
    PR1662_CLEANER_RELEASE_RUN_ID: {
        "pull_request": 1662, "gate_run_id": 46815111969,
        "base_sha": "d50e11852bb7a638910ebb841e664c8ea8db564b",
        "head_sha": "c3d9abed278062a400fdfe8180c5ae05ec8cf81b",
        "merge_sha": "d5d0a4ad7d29aeef0a7e7591e261302fd3d0d6db",
        "operation_id": "release-v3-0a7ba1ba642ade35595865412bad267e",
    },
    PR1681_CLEANER_RELEASE_RUN_ID: {
        "pull_request": 1681, "gate_run_id": 47346718307,
        "base_sha": "e72e497e03b3c2186ccc1781531baf56b313d040",
        "head_sha": "53e10db4f7c75cb694c68529d0c6d0eca8844ac1",
        "merge_sha": "dd285aae4b726afe89b26f82675230c9711a1b19",
        "operation_id": "release-v3-3654850cde6de7b62156f85eb323c686",
    },
    PR1684_CLEANER_RELEASE_RUN_ID: {
        "pull_request": 1684, "gate_run_id": 47637108819,
        "base_sha": "42fff6ae967043a6f02fc8f5ebfa4dc550a2b816",
        "head_sha": "42605c8f63c2bf4643e458d4fa2a391dfd13fd84",
        "merge_sha": "0171cd278ac2cd11c13fd7aa05fe8a003b8d5cc2",
        "operation_id": "release-v3-72a35521d040a53e88c1065f7b0ed18c",
    },
    PR1688_CLEANER_RELEASE_RUN_ID: {
        "pull_request": 1688, "gate_run_id": 48055727667,
        "base_sha": "79fad9f608793c35531f1885c42e6e74600bad48",
        "head_sha": "322ba53829c039e939bbfaad69ffb80787e0f6ea",
        "merge_sha": "de7fcf3bfaabb3f0e4f1f7a41142805199b5c32b",
        "operation_id": "release-v3-d50dd4ed81820052bc8174be66d4760e",
    },
    PR1687_CLEANER_RELEASE_RUN_ID: {
        "pull_request": 1687, "gate_run_id": 48060050288,
        "base_sha": "daa8a8d6a3a152718c626766c974284bdc679203",
        "head_sha": "56c0a82eccc2bf5a7efebe86fd575a9ea395065a",
        "merge_sha": "0ed8b34fcfac09b071de1820cd9e01257cdc6e15",
        "operation_id": "release-v3-792d9f8edfb35521a342cf8edb462f4c",
    },
}

# This final storage readback failed before activation and the required cleaner
# probe. Keep the ordinary storage tail, including its first activation, but do
# not complete its metadata until the canonical before_complete probe passes.
STORAGE_TAIL_PRECOMPLETE_RUN_ID = 42687135829
STORAGE_TAIL_PRECOMPLETE_PROFILE = {
    "pull_request": 1604, "gate_run_id": 42622619635,
    "base_sha": "deb3c2922c93a1b321397bbe222762fe16d6fb2e",
    "head_sha": "d88aff18833213ae4be3d48bbe8d86d905359f2a",
    "merge_sha": "8f32cd7f6fbc436770d4d297b7fb4dbc3486b719",
    "operation_id": "release-v3-2cc2ff1cbc3bc183ba33b5fd843ab352",
}

# Exact first storage-status refusal after sync/metadata, before dependencies.
PREDEPENDENCY_RELEASE_RUN_ID = 37598234406
PREDEPENDENCY_PROFILE = {
    "pull_request": 1409, "gate_run_id": 37597673218,
    "base_sha": "91f3403fa9b757b088b6193b26bfe39674e62ac2",
    "head_sha": "d86ec9b4901e7b6003c9103eb911657316cc8a2e",
    "merge_sha": "e4c588c2ea10c47d08b08356a5fb7ac9b355bc3a",
    "operation_id": "release-v3-7ca7bab1c8bd5f26688428dd71193570",
}
PREDEPENDENCY_PREVIOUS_RUN_ID = 37552375993
PREDEPENDENCY_PREVIOUS_PROFILE = {
    "pull_request": 1408, "gate_run_id": 37549993481,
    "base_sha": "2288678a2a96e9c71bf8ec79adf9aa0c3b09f1c6",
    "head_sha": "93e65c585155ac0ce04a0b264978d72897fb5ca8",
    "merge_sha": PREDEPENDENCY_PROFILE["base_sha"],
    "deployed_sha": PREDEPENDENCY_PROFILE["base_sha"],
    "operation_id": "release-v3-54152c265a0e767031310ac6a80fe55c",
}

PREDEPENDENCY_PROFILES = {
    PREDEPENDENCY_RELEASE_RUN_ID: {
        "receipt": PREDEPENDENCY_PROFILE,
        "previous_run_id": PREDEPENDENCY_PREVIOUS_RUN_ID,
        "previous_receipt": PREDEPENDENCY_PREVIOUS_PROFILE,
        "previous_event": "workflow_run", "previous_run_head": PREDEPENDENCY_PREVIOUS_PROFILE["base_sha"],
        "first_storage_line": 1206, "final_storage_line": 1238, "unit_transitions": {},
        "autoanswers_timer_state": "enabled",
    },
    41205730174: {
        "receipt": {'pull_request': 1512, 'gate_run_id': 41203878113, 'base_sha': '5af5f71f8bcb6d4eddef822f6665d87565ef8481', 'head_sha': '320f145fe5dcc9893ce427c0870c85f6e6640103', 'merge_sha': 'd9a30f31b1efd68b83305a987af09cd0255de1b5', 'operation_id': 'release-v3-199d1053ceb3afc47878fad531f82292'},
        "previous_run_id": 40951711462, "previous_receipt": {'pull_request': 1508, 'gate_run_id': 40946575270, 'base_sha': 'a6a73ebf3bba58cdba4ee4681182a20d81c0a77d', 'head_sha': '5f6af410ce6b265d0924c3c5f340e20f9379863b', 'merge_sha': '167916cc38ec11a95a303493a324977579a806b1', 'deployed_sha': '167916cc38ec11a95a303493a324977579a806b1', 'operation_id': 'release-v3-922612b688a5026f38c7799dc7cd89be'},
        "previous_event": 'workflow_dispatch', "previous_run_head": 'a6a73ebf3bba58cdba4ee4681182a20d81c0a77d',
        "first_storage_line": 1231, "final_storage_line": 1263,
        "autoanswers_timer_state": "disabled",
        "unit_transitions": {
            "artifacts/registry_upload_http_entrypoint/systemd/wb-core-web-vitrina-finished-snapshot.service": {
                "before": "e6941501a01edccdff523c511805d048c1f87ff7",
                "after": "a81fd77e0ab57c7e3a33641c95a412ae9cddc9e4",
            },
        },
    },
}


BUYER_CHROME_RELEASE_RUN_ID = 41820909577
BUYER_CHROME_PROFILE = {
    "receipt": {
        "pull_request": 1570, "gate_run_id": 41814633119,
        "base_sha": "78cad7d088fd5377c8fbb1c7cd5ad1ccb04a6880",
        "head_sha": "321b6ea8b1f0eeb1081a3cc9e57fb91924075409",
        "merge_sha": "a057f334f5e25d6f63bf256a53f017d3b13b3f65",
        "operation_id": "release-v3-0a5490564fc9a849623c43976fe9ebbe",
    },
    "previous_run_id": 41810395795,
    "previous_receipt": {
        "pull_request": 1555, "gate_run_id": 41810214857,
        "base_sha": "a8271777021e04dbb0159c83602396440c78e84b",
        "head_sha": "e4aea06e40c8f12ee270de3e32ebf5353f4e1f69",
        "merge_sha": "78cad7d088fd5377c8fbb1c7cd5ad1ccb04a6880",
        "deployed_sha": "78cad7d088fd5377c8fbb1c7cd5ad1ccb04a6880",
        "operation_id": "release-v3-0921fcf8ae1f590224ad534d909b21e2",
    },
    "previous_event": "workflow_dispatch",
    "previous_run_head": "a8271777021e04dbb0159c83602396440c78e84b",
    "first_storage_line": 1231, "final_storage_line": 1263,
    "buyer_deploy_line": 1239, "buyer_guard_line": 149,
    "autoanswers_timer_state": "disabled", "unit_transitions": {},
}
PREDEPENDENCY_PROFILES[BUYER_CHROME_RELEASE_RUN_ID] = BUYER_CHROME_PROFILE


def _predependency_profile(release_run_id=PREDEPENDENCY_RELEASE_RUN_ID):
    if release_run_id not in PREDEPENDENCY_PROFILES:
        raise RecoveryError("predependency-release-not-reviewed")
    return PREDEPENDENCY_PROFILES[release_run_id]


def _predependency_profile_for_merge(merge):
    matches = [p for p in PREDEPENDENCY_PROFILES.values() if p["receipt"]["merge_sha"] == merge]
    if len(matches) != 1:
        raise RecoveryError("predependency-target-not-exact")
    return matches[0]


# Only these reviewed receipts admit the local commit-before-job failure lane.
SQLITE_ACTIVATION_PROFILES = {
    EXPECTED_ACTIVATION_RELEASE_RUN_ID: {
        "pull_request": EXPECTED_ACTIVATION_PR,
        "gate_run_id": EXPECTED_ACTIVATION_GATE_RUN_ID,
        "merge_sha": EXPECTED_ACTIVATION_MERGE_SHA,
    },
    37356285295: {
        "pull_request": 1386,
        "gate_run_id": 37355289217,
        "base_sha": "994531c108678830ed0722643aa5505ea949f846",
        "head_sha": "83c6bcbd122eb41b94770fcabb23b09ffd5522ae",
        "merge_sha": "073f62de40c99eb3c58e60d0f27580a962102831",
        "invocation_id": "e0f0a3db980847c48065e57ee853b409",
    },
}


def _sqlite_activation_profile(release_run_id: int) -> Mapping[str, Any]:
    profile = SQLITE_ACTIVATION_PROFILES.get(release_run_id)
    if profile is None:
        raise RecoveryError("sqlite-activation-release-not-supported")
    return profile


class RecoveryCase(str, Enum):
    STORAGE_TAIL = "storage-tail"
    PREDEPENDENCY_STORAGE = "exact-predependency-storage-tail"
    BUYER_CHROME_RESERVE = "exact-installed-buyer-chrome-reserve-tail"
    SELECTIVE_B9_ACTIVATION = "normal-b9-activation-tail"
    REGISTRY_PRECHECK_ACTIVATION = "normal-registry-precheck-activation-tail"
    WORKER_HEALTH_PRECHECK_ACTIVATION = "normal-worker-health-precheck-activation-tail"
    SQLITE_ACTIVATION = "sqlite-activation-tail"


def recovery_case(release_run_id: int) -> RecoveryCase:
    if release_run_id == BUYER_CHROME_RELEASE_RUN_ID:
        return RecoveryCase.BUYER_CHROME_RESERVE
    if release_run_id in PREDEPENDENCY_PROFILES:
        return RecoveryCase.PREDEPENDENCY_STORAGE
    if release_run_id in SQLITE_ACTIVATION_PROFILES:
        return RecoveryCase.SQLITE_ACTIVATION
    if release_run_id == EXPECTED_SELECTIVE_RUN_ID:
        return RecoveryCase.SELECTIVE_B9_ACTIVATION
    return RecoveryCase.STORAGE_TAIL


def nested_cleaner_evidence(release_run_id: int):
    from ci.pr1635_cleaner_evidence import CASES
    return CASES.get(release_run_id)


def cleaner_completion_case(case: RecoveryCase, release_run_id: int) -> bool:
    return case is RecoveryCase.STORAGE_TAIL and (
        release_run_id in CLEANER_PROFILES or nested_cleaner_evidence(release_run_id) is not None
    )


def cleaner_merge(release_run_id: int) -> str:
    if nested := nested_cleaner_evidence(release_run_id):
        return nested.profile['PROFILE']['merge_sha']
    return CLEANER_PROFILES[release_run_id]['merge_sha']


def storage_tail_precomplete_case(case: RecoveryCase, release_run_id: int) -> bool:
    return case is RecoveryCase.STORAGE_TAIL and release_run_id == STORAGE_TAIL_PRECOMPLETE_RUN_ID


def unchanged_dependency_tail_case(case: RecoveryCase) -> bool:
    return case in {RecoveryCase.PREDEPENDENCY_STORAGE, RecoveryCase.BUYER_CHROME_RESERVE}


def normal_activation_tail_case(case: RecoveryCase) -> bool:
    return case in {
        RecoveryCase.PREDEPENDENCY_STORAGE,
        RecoveryCase.BUYER_CHROME_RESERVE,
        RecoveryCase.SELECTIVE_B9_ACTIVATION,
        RecoveryCase.REGISTRY_PRECHECK_ACTIVATION,
        RecoveryCase.WORKER_HEALTH_PRECHECK_ACTIVATION,
    }


def _registry_precheck_failure_matches(text: str, gate_run_id: int) -> bool:
    required = (
        "deploy_current_checkout",
        "wb_autoanswers_activation.py prepare-deploy",
        "registry_state_before = unit_state(registry_service)",
        "RuntimeError: systemd quiesce service state is invalid: wb-core-registry-http.service",
        "returned non-zero exit status 1",
        f'--workflow-run-id "{gate_run_id}"',
    )
    return all(item in text for item in required)


def _worker_health_precheck_failure_matches(text: str, gate_run_id: int) -> bool:
    required = (
        "deploy_current_checkout",
        "wb_autoanswers_activation.py prepare-deploy",
        "service_states_before = [unit_state(unit) for unit in services]",
        "RuntimeError: systemd quiesce unit is unhealthy: wb-core-autoanswers-worker.service",
        "subprocess.CalledProcessError: Command",
        "returned non-zero exit status 1",
    )
    return all(item in text for item in required) and _storage_tail_gate_argument_matches(text, gate_run_id)


def _activation_case_from_log(raw_log: bytes, gate_run_id: int) -> RecoveryCase:
    text = raw_log.decode("utf-8", errors="replace")
    registry = _registry_precheck_failure_matches(text, gate_run_id)
    worker = _worker_health_precheck_failure_matches(text, gate_run_id)
    storage = 'run_stage("readback", root_storage_commands["status_artifact_readback"])' in text
    if (registry or worker) and (registry and worker or storage):
        raise RecoveryError("failed-stage-ambiguous-activation-precheck")
    if registry:
        return RecoveryCase.REGISTRY_PRECHECK_ACTIVATION
    if worker:
        return RecoveryCase.WORKER_HEALTH_PRECHECK_ACTIVATION
    return RecoveryCase.STORAGE_TAIL


REMOTE_DIAGNOSTIC_CATEGORIES = frozenset(
    {
        "system-exit",
        "subprocess",
        "http",
        "url",
        "json",
        "file-not-found",
        "permission",
        "timeout",
        "os",
        "generic",
    }
)


class RecoveryError(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def exact_sha(value: Any, label: str) -> str:
    try:
        return release.exact_sha(value, label)
    except release.RunnerError as exc:
        raise RecoveryError(exc.reason) from exc


def _zip_files(raw: bytes, label: str) -> dict[str, bytes]:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            names = [name for name in archive.namelist() if not name.endswith("/")]
            if not names or len(names) > 100:
                raise RecoveryError(f"{label}-shape-invalid")
            return {name: archive.read(name) for name in names}
    except zipfile.BadZipFile as exc:
        raise RecoveryError(f"{label}-invalid") from exc


def _json_file(files: Mapping[str, bytes], basename: str, label: str) -> dict[str, Any]:
    matches = [raw for name, raw in files.items() if Path(name).name == basename]
    if len(matches) != 1:
        raise RecoveryError(f"{label}-count-invalid")
    try:
        value = json.loads(matches[0])
    except json.JSONDecodeError as exc:
        raise RecoveryError(f"{label}-invalid") from exc
    if not isinstance(value, dict):
        raise RecoveryError(f"{label}-shape-invalid")
    return value


def recovery_operation_id(release_run_id: int, original: Mapping[str, Any]) -> str:
    identity = {
        "release_run_id": int(release_run_id),
        "gate_run_id": int(original["gate_run_id"]),
        "pull_request": int(original["pull_request"]),
        "base_sha": original["base_sha"],
        "head_sha": original["head_sha"],
        "merge_sha": original["merge_sha"],
        "original_operation_id": original["operation_id"],
    }
    return "release-recovery-v1-" + digest(canonical_bytes(identity))[:32]


def _comment_payload(body: str, marker: str) -> dict[str, Any] | None:
    if marker not in body:
        return None
    match = re.search(r"```json\s*(\{.*?\})\s*```", body, re.DOTALL)
    if match is None:
        raise RecoveryError("recovery-comment-invalid")
    try:
        value = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise RecoveryError("recovery-comment-invalid") from exc
    if not isinstance(value, dict):
        raise RecoveryError("recovery-comment-invalid")
    return value


def _matching_comments(client: release.GitHub, pr: int, marker: str) -> list[dict[str, Any]]:
    values: list[Mapping[str, Any]] = []
    for page in range(1, 11):
        payload = client.get(f"/issues/{pr}/comments?per_page=100&page={page}")
        if not isinstance(payload, list) or any(not isinstance(item, Mapping) for item in payload):
            raise RecoveryError("recovery-comments-invalid")
        values.extend(payload)
        if len(payload) < 100:
            break
    else:
        raise RecoveryError("recovery-comments-pagination-unbounded")
    found: list[dict[str, Any]] = []
    for item in values:
        parsed = _comment_payload(str(item.get("body") or ""), marker)
        if parsed is not None:
            if pr in {1692, 1697, 1699, 1701, 1716, 1719, 1722, 1724, 1725, 1726, 1730, 1733, 1746, 1748, 1751, 1779, 1804, 1811} and (item.get('user', {}).get('id') != 41898282
                    or item.get('user', {}).get('login') != 'github-actions[bot]'
                    or (item.get('performed_via_github_app') or {}).get('slug') != 'github-actions'):
                raise RecoveryError(f'pr{pr}-untrusted-release-marker')
            found.append(parsed)
    return found


def installed_completion(release_run_id):
    if release_run_id == 48292555958:
        from ci import pr1697_completion
        return pr1697_completion
    if release_run_id == 48337684386:
        from ci import pr1699_completion
        return pr1699_completion
    if release_run_id == 49095075297:
        from ci import pr1716_completion
        return pr1716_completion
    if release_run_id == 49126077841:
        from ci import pr1719_completion
        return pr1719_completion
    if release_run_id == 49181049944:
        from ci import pr1722_completion
        return pr1722_completion
    if release_run_id == 49256332570:
        from ci import pr1724_completion
        return pr1724_completion
    if release_run_id == 49296549511:
        from ci import pr1725_completion
        return pr1725_completion
    if release_run_id == 49308099319:
        from ci import pr1730_completion
        return pr1730_completion
    if release_run_id == 49318006607:
        from ci import pr1726_completion
        return pr1726_completion
    if release_run_id == 49325270878:
        from ci import pr1733_completion
        return pr1733_completion
    if release_run_id == 49627555498:
        from ci import pr1746_completion
        return pr1746_completion
    if release_run_id == 49672904667:
        from ci import pr1748_completion
        return pr1748_completion
    if release_run_id == 49688804199:
        from ci import pr1751_completion
        return pr1751_completion
    if release_run_id == 52543065964:
        from ci import pr1804_completion
        return pr1804_completion
    if release_run_id == 50541432918:
        from ci import pr1779_completion
        return pr1779_completion
    return None


def _validate_original_receipt(
    value: Mapping[str, Any], *, case: RecoveryCase = RecoveryCase.STORAGE_TAIL,
    release_run_id: int = EXPECTED_ACTIVATION_RELEASE_RUN_ID,
) -> dict[str, Any]:
    if release_run_id == PR1701_RUN:
        from ci import pr1701_secondary_recovery as workers
        workers.require(value == workers.SOURCE, 'original-receipt')
        return dict(value)
    if profile := installed_completion(release_run_id):
        return profile.validate_original_receipt(value)
    required = {
        "schema": release.RECEIPT_SCHEMA,
        "state": "blocked",
        "reason": "CalledProcessError",
        "release_kind": "live_runtime",
        "deployed_sha": None,
    }
    if any(value.get(key) != expected for key, expected in required.items()):
        raise RecoveryError("original-receipt-not-eligible")
    normalized = dict(value)
    normalized["pull_request"] = int(value.get("pull_request") or 0)
    normalized["gate_run_id"] = int(value.get("gate_run_id") or 0)
    if normalized["pull_request"] <= 0 or normalized["gate_run_id"] <= 0:
        raise RecoveryError("original-receipt-identity-invalid")
    for key in ("base_sha", "head_sha", "merge_sha"):
        normalized[key] = exact_sha(value.get(key), key.replace("_", "-"))
    operation = str(value.get("operation_id") or "")
    if not operation.startswith("release-v3-"):
        raise RecoveryError("original-operation-invalid")
    normalized["operation_id"] = operation
    if storage_tail_precomplete_case(case, release_run_id) and any(
        normalized.get(key) != expected for key, expected in STORAGE_TAIL_PRECOMPLETE_PROFILE.items()
    ):
        raise RecoveryError("original-receipt-not-exact-storage-precomplete")
    if case is RecoveryCase.SELECTIVE_B9_ACTIVATION and (
        normalized["base_sha"] != EXPECTED_SELECTIVE_ORIGINAL_BASE_SHA
        or normalized["merge_sha"] != EXPECTED_SELECTIVE_MERGE_SHA
    ):
        raise RecoveryError("original-receipt-not-exact-selective-b9")
    if unchanged_dependency_tail_case(case):
        if (case is RecoveryCase.BUYER_CHROME_RESERVE) != (release_run_id == BUYER_CHROME_RELEASE_RUN_ID):
            raise RecoveryError("buyer-chrome-receipt-case-mismatch")
        if release_run_id not in PREDEPENDENCY_PROFILES or any(normalized.get(key) != expected for key, expected in _predependency_profile(release_run_id)["receipt"].items()):
            raise RecoveryError("original-receipt-not-exact-predependency-storage")
    if cleaner_completion_case(case, release_run_id):
        if release_run_id not in CLEANER_PROFILES or any(normalized.get(k) != v for k, v in CLEANER_PROFILES[release_run_id].items()):
            raise RecoveryError("original-receipt-not-exact-cleaner-completion")
    if case is RecoveryCase.SQLITE_ACTIVATION:
        profile = _sqlite_activation_profile(release_run_id)
        if any(normalized.get(key) != profile[key]
               for key in ("pull_request", "gate_run_id", "base_sha", "head_sha", "merge_sha")
               if key in profile):
            raise RecoveryError("original-receipt-not-exact-sqlite-activation")
    return normalized


def _storage_tail_gate_argument_matches(text: str, gate_run_id: int, *, runner_path="apps/github_release_runner.py", allow_expanded=True) -> bool:
    if allow_expanded and f'--workflow-run-id "{gate_run_id}"' in text:
        return True
    # GitHub logs the canonical command before shell expansion. Bind its variable
    # to the single env value in that same immutable step, not elsewhere in output.
    command = (f'python3 {runner_path} run --workflow-run-id '
               '"$GATE_RUN_ID" --output "$RUNNER_TEMP/release-receipt.json"')
    clean = re.sub(r"\x1b\[[0-9;]*m", "", text)
    clean = re.sub(r"(?m)^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d+Z ", "", clean)
    lines = clean.splitlines()
    starts = [i for i, line in enumerate(lines) if line == "##[group]Run " + command]
    if len(starts) != 1 or clean.count(command) != 2:
        return False
    start = starts[0]
    ends = [i for i in range(start + 1, min(start + 65, len(lines)))
            if lines[i] == "##[endgroup]"]
    if not ends:
        return False
    group = lines[start + 1:ends[0]]
    bindings = re.findall(r"(?m)^  GATE_RUN_ID: (.*)$", clean)
    return (bool(group) and group[0] == command
            and "shell: /usr/bin/bash -e {0}" in group and "env:" in group
            and not any(line.startswith("##[group]") for line in group)
            and bindings == [str(gate_run_id)]
            and group.count(f"  GATE_RUN_ID: {gate_run_id}") == 1)


def _prove_failed_stage(
    raw_log: bytes, gate_run_id: int, job_name: str, *, case: RecoveryCase = RecoveryCase.STORAGE_TAIL,
    release_run_id: int = EXPECTED_ACTIVATION_RELEASE_RUN_ID,
) -> dict[str, Any]:
    if release_run_id == PR1701_RUN:
        from ci.pr1701_secondary_recovery import prove_failure
        return prove_failure(raw_log, gate_run_id, job_name)
    if profile := installed_completion(release_run_id):
        return profile.prove_job(raw_log, gate_run_id, job_name)
    text = raw_log.decode("utf-8", errors="replace")
    if release_run_id == PR1692_RUN:
        from ci.pr1692_completion import prove_job
        return prove_job(raw_log, gate_run_id, job_name)
    if nested := nested_cleaner_evidence(release_run_id):
        return nested.prove_job(raw_log, gate_run_id, job_name)
    if release_run_id in {45470334066, 45514713724, 45797154129, 46407514675, 46611740739, 46873618315, 47056466695, 47289240476, 53211290872}:
        from ci.pr1623_presync_recovery import prove_failure
        return prove_failure(raw_log, gate_run_id, job_name, release_run_id=release_run_id)
    if cleaner_completion_case(case, release_run_id):
        bounded_deploy_lines = {
            CLEANER_BOUNDED_LISTENER_RUN_ID: 1285,
            PR1628_CLEANER_RELEASE_RUN_ID: 1285,
            PR1639_CLEANER_RELEASE_RUN_ID: 1285,
            PR1651_CLEANER_RELEASE_RUN_ID: 1286,
            PR1660_CLEANER_RELEASE_RUN_ID: 1286,
            PR1662_CLEANER_RELEASE_RUN_ID: 1286,
            PR1681_CLEANER_RELEASE_RUN_ID: 1286,
            PR1684_CLEANER_RELEASE_RUN_ID: 1286,
            PR1688_CLEANER_RELEASE_RUN_ID: 1286,
            PR1687_CLEANER_RELEASE_RUN_ID: 1286,
        }
        bounded_listener = release_run_id in bounded_deploy_lines
        deploy_line = bounded_deploy_lines.get(release_run_id, 1282)
        required = (
            f"line {deploy_line}, in deploy_current_checkout",
            'run_stage("readback",cleaner_precomplete_probe_command,allow_transport_reconciliation=False)',
            "apps/search_cluster_cleaner_release_probe.py --phase before_complete",
            "--expected-sha " + CLEANER_PROFILES[release_run_id]["merge_sha"],
            CLEANER_PROFILES[release_run_id]["operation_id"],
            '{"status": "skipped_maintenance", "reason": "skipped_maintenance"}',
            "RuntimeError: cleaner listener not ready for before_complete" if bounded_listener else "ConnectionRefusedError",
            "returned non-zero exit status 1.",
        )
        if bounded_listener:
            required += ("line 30, in _listener_ready",)
        failures = re.findall(r"(?:subprocess\.)?CalledProcessError:.*?returned non-zero exit status (\d+)", text, re.DOTALL)
        if (release_run_id not in CLEANER_PROFILES or gate_run_id != CLEANER_PROFILES[release_run_id]["gate_run_id"]
                or any(item not in text for item in required)
                or not _storage_tail_gate_argument_matches(text, gate_run_id,
                    runner_path="ci/github_release_runner.py" if bounded_listener else "apps/github_release_runner.py",
                    allow_expanded=not bounded_listener)
                or failures != ["1"] or "exit status 255" in text):
            raise RecoveryError("failed-stage-not-exact-cleaner-completion")
        return {"job_name": job_name, "job_log_sha256": digest(raw_log),
                "stage": "cleaner-before-complete", "exit_status": 1}
    if case is RecoveryCase.BUYER_CHROME_RESERVE:
        if release_run_id != BUYER_CHROME_RELEASE_RUN_ID:
            raise RecoveryError("buyer-chrome-release-not-reviewed")
        profile = _predependency_profile(release_run_id)
        required = (
            f"line {profile['buyer_deploy_line']}, in deploy_current_checkout",
            'run_stage("dependencies", buyer_chrome_install_command)',
            f"line {profile['buyer_guard_line']}, in install",
            'raise RuntimeError("root storage reserve would be breached")',
            "RuntimeError: root storage reserve would be breached",
            "python3 apps/wb_buyer_chrome_runtime.py",
            "returned non-zero exit status 1.",
        )
        failures = re.findall(r"(?:subprocess\.)?CalledProcessError:.*?returned non-zero exit status (\d+)", text, re.DOTALL)
        if (release_run_id != BUYER_CHROME_RELEASE_RUN_ID
                or gate_run_id != profile['receipt']['gate_run_id']
                or any(item not in text for item in required)
                or not _storage_tail_gate_argument_matches(text, gate_run_id, runner_path="ci/github_release_runner.py", allow_expanded=False)
                or failures != ["1"] or "exit status 255" in text
                or "root storage reserve changed before copy" in text
                or 'run_stage("restart", restart_command)' in text
                or 'run_stage("readback", root_storage_commands["status_artifact_readback"])' in text):
            raise RecoveryError("failed-stage-not-exact-buyer-chrome-initial-reserve")
        return {"job_name": job_name, "job_log_sha256": digest(raw_log),
                "stage": "buyer-chrome-initial-reserve-before-mutation", "exit_status": 1}
    if case is RecoveryCase.PREDEPENDENCY_STORAGE:
        profile = _predependency_profile(release_run_id)
        required = (
            "deploy_current_checkout", f"line {profile['first_storage_line']}, in deploy_current_checkout",
            'run_stage("root-storage-status", root_storage_commands["status"])',
            "apps/root_storage_policy.py", "status --output", "--fail-on-unregistered",
            "returned non-zero exit status 2.",
        )
        if (gate_run_id != profile["receipt"]["gate_run_id"] or any(item not in text for item in required)
                or not _storage_tail_gate_argument_matches(text, gate_run_id)):
            raise RecoveryError("failed-stage-not-exact-predependency-storage-exit2")
        failures = re.findall(r"(?:subprocess\.)?CalledProcessError:.*?returned non-zero exit status (\d+)", text, re.DOTALL)
        if failures != ["2"] or "exit status 255" in text or f"line {profile['final_storage_line']}, in deploy_current_checkout" in text:
            raise RecoveryError("failed-stage-not-definite-single-exit2")
        return {"job_name": job_name, "job_log_sha256": digest(raw_log),
                "stage": "first-root-storage-status-before-dependencies", "exit_status": 2}
    if case is RecoveryCase.SQLITE_ACTIVATION:
        profile = _sqlite_activation_profile(release_run_id)
        if gate_run_id != profile["gate_run_id"]:
            raise RecoveryError("failed-stage-not-exact-sqlite-activation-exit1")
        merge = profile["merge_sha"]
        unit = f"wb-core-change-registry-activation@{merge}.service"
        required = (
            "deploy_current_checkout", "run_stage(",
            f"systemctl start {unit}", "activation-status",
            f"--deployed-sha {merge}",
            f'--workflow-run-id "{gate_run_id}"', "returned non-zero exit status 1",
        )
        if any(item not in text for item in required):
            raise RecoveryError("failed-stage-not-exact-sqlite-activation-exit1")
        failures = re.findall(r"(?:subprocess\.)?CalledProcessError:.*?returned non-zero exit status (\d+)", text, re.DOTALL)
        if failures != ["1"] or "exit status 255" in text:
            raise RecoveryError("failed-stage-not-definite-single-exit1")
        return {"job_name": job_name, "job_log_sha256": digest(raw_log),
                "stage": "change-registry-activation", "exit_status": 1, "unit": unit}
    if case is RecoveryCase.SELECTIVE_B9_ACTIVATION:
        required = ("deploy_current_checkout", "wb_autoanswers_activation.py prepare-deploy",
                    "wb-core-autoanswers-worker.service", "returned non-zero exit status 1",
                    f'--workflow-run-id "{gate_run_id}"')
        if any(item not in text for item in required):
            raise RecoveryError("failed-stage-not-autoanswers-drain-exit1")
        failures = re.findall(r"subprocess\.CalledProcessError: Command .*?returned non-zero exit status (\d+)", text, re.DOTALL)
        if failures != ["1"] or "exit status 255" in text:
            raise RecoveryError("failed-stage-not-definite-single-exit1")
        return {"job_name": job_name, "job_log_sha256": digest(raw_log),
                "stage": "autoanswers-prepare-deploy-drain", "exit_status": 1,
                "unit": "wb-core-autoanswers-worker.service"}
    if case is RecoveryCase.REGISTRY_PRECHECK_ACTIVATION:
        if not _registry_precheck_failure_matches(text, gate_run_id):
            raise RecoveryError("failed-stage-not-registry-precheck-exit1")
        failures = re.findall(r"(?:subprocess\.)?CalledProcessError:.*?returned non-zero exit status (\d+)", text, re.DOTALL)
        if failures != ["1"] or "exit status 255" in text:
            raise RecoveryError("failed-stage-not-definite-single-exit1")
        return {"job_name": job_name, "job_log_sha256": digest(raw_log),
                "stage": "autoanswers-prepare-deploy-registry-precheck", "exit_status": 1,
                "unit": "wb-core-registry-http.service"}
    if case is RecoveryCase.WORKER_HEALTH_PRECHECK_ACTIVATION:
        if not _worker_health_precheck_failure_matches(text, gate_run_id):
            raise RecoveryError("failed-stage-not-worker-health-precheck-exit1")
        failures = re.findall(r"(?:subprocess\.)?CalledProcessError:.*?returned non-zero exit status (\d+)", text, re.DOTALL)
        if failures != ["1"] or "exit status 255" in text:
            raise RecoveryError("failed-stage-not-definite-single-exit1")
        return {"job_name": job_name, "job_log_sha256": digest(raw_log),
                "stage": "autoanswers-prepare-deploy-worker-health-precheck", "exit_status": 1,
                "unit": "wb-core-autoanswers-worker.service"}
    required = ("deploy_current_checkout", 'run_stage("readback", root_storage_commands["status_artifact_readback"])',
                "apps/root_storage_policy.py", "status-readback", "returned non-zero exit status 3")
    gate_bound = any(_storage_tail_gate_argument_matches(text, gate_run_id, runner_path=path)
                     for path in ("apps/github_release_runner.py", "ci/github_release_runner.py"))
    if any(item not in text for item in required) or not gate_bound:
        raise RecoveryError("failed-stage-not-root-storage-readback-exit3")
    failures = re.findall(r"subprocess\.CalledProcessError: Command .*?returned non-zero exit status (\d+)", text, re.DOTALL)
    if failures != ["3"] or "exit status 255" in text:
        raise RecoveryError("failed-stage-not-definite-single-exit3")
    return {"job_name": job_name, "job_log_sha256": digest(raw_log),
            "stage": "root-storage-status-artifact-readback", "exit_status": 3}


def _canonical_manual_release(run: Mapping[str, Any], release_run_id: int) -> bool:
    """Manual Runner origin only; receipt/Gate/merge/operation proofs still follow."""
    repository = run.get("repository")
    head_repository = run.get("head_repository")
    return (
        run.get("event") == "workflow_dispatch"
        and type(run.get("id")) is int and run["id"] == release_run_id
        and type(run.get("run_attempt")) is int and run["run_attempt"] == 1
        and run.get("head_branch") == "main"
        and isinstance(repository, Mapping) and repository.get("full_name") == REPOSITORY
        and isinstance(head_repository, Mapping) and head_repository.get("full_name") == REPOSITORY
    )


def collect_evidence(client: release.GitHub, release_run_id: int) -> dict[str, Any]:
    if nested := nested_cleaner_evidence(release_run_id):
        return nested.collect(client)
    case = recovery_case(release_run_id)
    run = client.get(f"/actions/runs/{release_run_id}")
    reasons: list[str] = []
    if client.repository != REPOSITORY:
        reasons.append("repository-mismatch")
    if run.get("name") != RELEASE_WORKFLOW or run.get("path") != RELEASE_WORKFLOW_PATH:
        reasons.append("release-workflow-mismatch")
    manual_release = _canonical_manual_release(run, release_run_id)
    if release_run_id == 49256332570:
        from ci.pr1724_completion import verify_attempts
        verify_attempts(client, run)
    elif release_run_id == 49672904667:
        from ci.pr1748_completion import verify_attempts
        verify_attempts(client, run)
    elif release_run_id == 49688804199:
        from ci.pr1751_completion import verify_attempts
        verify_attempts(client, run)
    elif release_run_id == 52543065964:
        from ci.pr1804_completion import verify_attempts
        verify_attempts(client, run)
    elif release_run_id == 50541432918:
        from ci.pr1779_completion import verify_attempts
        verify_attempts(client, run)
    elif (run.get("event") != "workflow_run" and not manual_release) or run.get("run_attempt") != 1:
        reasons.append("release-provenance-invalid")
    if run.get("status") != "completed" or run.get("conclusion") != "failure":
        reasons.append("release-not-failed")
    if reasons:
        raise RecoveryError(",".join(sorted(reasons)))

    artifacts = client.get(f"/actions/runs/{release_run_id}/artifacts?per_page=100")
    candidates = [
        item
        for item in (artifacts.get("artifacts") or [])
        if str(item.get("name") or "").startswith("release-receipt-")
        and item.get("expired") is not True
    ]
    if len(candidates) != 1:
        raise RecoveryError("original-receipt-artifact-count-invalid")
    artifact = candidates[0]
    raw_receipt = client.request(
        "GET", f"/actions/artifacts/{int(artifact['id'])}/zip", raw=True
    )
    original = _validate_original_receipt(
        _json_file(_zip_files(raw_receipt, "original-receipt-artifact"), "release-receipt.json", "original-receipt"), case=case, release_run_id=release_run_id
    )
    gate_id = int(original["gate_run_id"])
    if case is RecoveryCase.SELECTIVE_B9_ACTIVATION and (gate_id != EXPECTED_SELECTIVE_GATE_RUN_ID or original["head_sha"] != EXPECTED_SELECTIVE_HEAD_SHA):
        raise RecoveryError("selective-original-gate-or-head-not-exact")
    if artifact.get("name") != f"release-receipt-{gate_id}":
        raise RecoveryError("original-receipt-artifact-binding-invalid")

    jobs_payload = client.get(f"/actions/runs/{release_run_id}/jobs?filter=latest&per_page=100")
    jobs = jobs_payload.get("jobs") if isinstance(jobs_payload, Mapping) else None
    if manual_release:
        route_jobs = [item for item in (jobs or []) if isinstance(item, Mapping)
                      and item.get("name") == "Route successful exact PR Gate plan"]
        if (len(route_jobs) != 1 or route_jobs[0].get("status") != "completed"
                or route_jobs[0].get("conclusion") != "success"):
            raise RecoveryError("manual-release-route-invalid")
    deployed_jobs = [
        item
        for item in (jobs or [])
        if isinstance(item, Mapping) and item.get("name") == "One-shot deployed release"
    ]
    if len(deployed_jobs) != 1:
        raise RecoveryError("release-deployed-job-count-invalid")
    deployed_job = deployed_jobs[0]
    profile = installed_completion(release_run_id)
    if profile and deployed_job.get('id') != profile.JOB:
        raise RecoveryError(f'pr{profile.PR}-original-job-id')
    if release_run_id == PR1701_RUN:
        from ci import pr1701_secondary_recovery as workers
        workers.require(deployed_job.get('id') == workers.JOB, 'original-job-id')
    if release_run_id == PR1692_RUN and deployed_job.get('id') != 147841081138:
        raise RecoveryError('pr1692-original-job-id')
    if release_run_id == 53211290872 and deployed_job.get('id') != 164780602062:
        raise RecoveryError('pr1811-original-job-id')
    failed_steps = [
        step
        for step in (deployed_job.get("steps") or [])
        if isinstance(step, Mapping) and step.get("conclusion") == "failure"
    ]
    if (
        deployed_job.get("status") != "completed"
        or deployed_job.get("conclusion") != "failure"
        or [step.get("name") for step in failed_steps]
        != ["Admit once, merge expected head once, deploy exact merge once, emit one receipt"]
    ):
        raise RecoveryError("release-deployed-job-shape-invalid")
    raw_log = client.request("GET", f"/actions/jobs/{int(deployed_job['id'])}/logs", raw=True)
    if case is RecoveryCase.STORAGE_TAIL:
        case = _activation_case_from_log(raw_log, gate_id)
    failure = _prove_failed_stage(raw_log, gate_id, str(deployed_job["name"]), case=case, release_run_id=release_run_id)
    if case is RecoveryCase.SQLITE_ACTIVATION:
        failure["job_started_at"] = str(deployed_job.get("started_at") or "")
        failure["job_completed_at"] = str(deployed_job.get("completed_at") or "")
        try:
            start = datetime.fromisoformat(failure["job_started_at"].replace("Z", "+00:00"))
            end = datetime.fromisoformat(failure["job_completed_at"].replace("Z", "+00:00"))
            if start.utcoffset() is None or end.utcoffset() is None or start >= end:
                raise ValueError("invalid job time")
        except ValueError as exc:
            raise RecoveryError("release-job-time-invalid") from exc
    if exact_sha(run.get("head_sha"), "release-run-head") != original["base_sha"]:
        raise RecoveryError("release-run-trusted-source-mismatch")
    gate_run, gate_plan = release.collect_plan(client, gate_id)
    if (
        gate_run.get("name") != release.WORKFLOW_NAME
        or gate_run.get("path") != release.WORKFLOW_PATH
        or gate_run.get("event") != "pull_request"
        or gate_run.get("run_attempt") != 1
        or gate_run.get("status") != "completed"
        or gate_run.get("conclusion") != "success"
        or not release.successful_jobs(client, gate_id)
    ):
        raise RecoveryError("original-gate-invalid")
    if (
        gate_plan.get("pull_request") != original["pull_request"]
        or gate_plan.get("base_sha") != original["base_sha"]
        or gate_plan.get("head_sha") != original["head_sha"]
        or gate_plan.get("release_kind") != "live_runtime"
        or exact_sha(gate_run.get("head_sha"), "gate-head") != original["head_sha"]
    ):
        raise RecoveryError("original-gate-binding-invalid")
    expected_operation = release.operation_id(
        gate_id,
        int(original["pull_request"]),
        str(original["base_sha"]),
        str(original["head_sha"]),
        str(gate_plan["plan_sha256"]),
    )
    if original["operation_id"] != expected_operation:
        raise RecoveryError("original-operation-binding-invalid")

    pr = client.get(f"/pulls/{original['pull_request']}")
    if (
        pr.get("merged") is not True
        or pr.get("state") != "closed"
        or pr.get("base", {}).get("ref") != "main"
        or pr.get("base", {}).get("repo", {}).get("full_name") != REPOSITORY
        or pr.get("head", {}).get("repo", {}).get("full_name") != REPOSITORY
        or exact_sha(pr.get("head", {}).get("sha"), "pr-head") != original["head_sha"]
        or exact_sha(pr.get("merge_commit_sha"), "pr-merge") != original["merge_sha"]
    ):
        raise RecoveryError("merged-pr-binding-invalid")
    commit = client.get(f"/git/commits/{original['merge_sha']}")
    parents = commit.get("parents") if isinstance(commit, Mapping) else None
    if not isinstance(parents, list) or [item.get("sha") for item in parents] != [original["base_sha"]]:
        raise RecoveryError("merge-parent-binding-invalid")

    original_marker = f"<!-- {release.RECEIPT_MARKER} operation={original['operation_id']} -->"
    original_comments = _matching_comments(client, original["pull_request"], original_marker)
    if len(original_comments) != 1 or canonical_bytes(original_comments[0]) != canonical_bytes(original):
        raise RecoveryError("original-blocked-receipt-comment-invalid")
    return {
        "release_run_id": int(release_run_id),
        "recovery_case": case.value,
        "release_run_head_sha": exact_sha(run.get("head_sha"), "release-run-head"),
        "original_receipt": original,
        "original_receipt_sha256": digest(canonical_bytes(original)),
        "gate_plan": gate_plan,
        "failure": failure,
    }


def _git(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=ROOT, check=check, text=True, capture_output=True
    )


def prove_repo_only_descendant(client: release.GitHub, original: Mapping[str, Any]) -> dict[str, Any]:
    merge = str(original["merge_sha"])
    current = exact_sha(_git(["rev-parse", "HEAD"]).stdout, "trusted-main")
    ref = client.get("/git/ref/heads/main")
    if exact_sha(ref.get("object", {}).get("sha"), "main-ref") != current:
        raise RecoveryError("trusted-main-remote-drift")
    if _git(["merge-base", "--is-ancestor", merge, current], check=False).returncode != 0:
        raise RecoveryError("trusted-main-not-target-descendant")
    if current == merge:
        return {
            "trusted_main_sha": current,
            "target_merge_sha": merge,
            "intervening_proof": "exact-target-no-intervening-commit",
            "intervening_paths": [],
            "intervening_plan_sha256": None,
            "intervening_release_kind": "exact_target",
            "intervening_commits": [],
        }
    commits = sorted(
        filter(None, _git(["rev-list", "--reverse", "--ancestry-path", f"{merge}..{current}"]).stdout.splitlines())
    )
    commit_proofs: list[dict[str, Any]] = []
    for commit in commits:
        commit = exact_sha(commit, "intervening-commit")
        parent_fields = _git(["show", "-s", "--format=%P", commit]).stdout.split()
        if len(parent_fields) != 1:
            raise RecoveryError("intervening-history-not-linear")
        parent = exact_sha(parent_fields[0], "intervening-parent")
        commit_paths = sorted(
            filter(None, _git(["diff", "--name-only", f"{parent}..{commit}"]).stdout.splitlines())
        )
        commit_plan = build_plan_from_paths(
            pull_request=int(original["pull_request"]),
            base=parent,
            head=commit,
            paths=commit_paths,
            file_exists=git_file_exists,
        )
        if not commit_paths or commit_plan.get("release_kind") != "repo_only":
            raise RecoveryError("intervening-commit-not-repo-only")
        commit_proofs.append(
            {
                "commit": commit,
                "parent": parent,
                "plan_sha256": commit_plan["plan_sha256"],
                "paths": commit_paths,
            }
        )
    paths = sorted(filter(None, _git(["diff", "--name-only", f"{merge}..{current}"]).stdout.splitlines()))
    plan = build_plan_from_paths(
        pull_request=int(original["pull_request"]),
        base=merge,
        head=current,
        paths=paths,
        file_exists=git_file_exists,
    )
    if not paths or plan.get("release_kind") != "repo_only":
        raise RecoveryError("intervening-diff-not-repo-only")
    guarded = _git(["diff", "--name-only", f"{merge}..{current}", "--", *RUNTIME_GUARD_PATHS]).stdout
    if guarded.strip():
        raise RecoveryError("runtime-contract-drift")
    return {
        "trusted_main_sha": current,
        "target_merge_sha": merge,
        "intervening_paths": paths,
        "intervening_plan_sha256": plan["plan_sha256"],
        "intervening_release_kind": plan["release_kind"],
        "intervening_commits": commit_proofs,
    }


def _remote_python_command(target: Any) -> list[str]:
    from apps import registry_upload_http_entrypoint_hosted_runtime as hosted

    return [*hosted._remote_shell_command(target, "python3 -")]


def _remote_failure_reason(returncode: int, stderr: str) -> str:
    fallback = f"remote-readback-failed-{returncode}"
    candidate = stderr.strip()
    if not candidate or len(candidate) > 512 or "\n" in candidate:
        return fallback
    try:
        diagnostic = json.loads(candidate)
    except json.JSONDecodeError:
        return fallback
    if not isinstance(diagnostic, dict):
        return fallback
    required = {"schema", "stage", "exception_category"}
    numeric_fields = {"guard_status", "subprocess_returncode", "http_status", "errno"}
    if not required <= diagnostic.keys() or not diagnostic.keys() <= required | numeric_fields:
        return fallback
    if diagnostic["schema"] != REMOTE_DIAGNOSTIC_SCHEMA:
        return fallback
    stage = diagnostic["stage"]
    exception_category = diagnostic["exception_category"]
    if not isinstance(stage, str) or stage not in REMOTE_DIAGNOSTIC_STAGES:
        return fallback
    if not isinstance(exception_category, str) or exception_category not in REMOTE_DIAGNOSTIC_CATEGORIES:
        return fallback
    optional = [name for name in numeric_fields if name in diagnostic]
    if len(optional) > 1:
        return fallback
    suffix = ""
    if optional:
        name = optional[0]
        value = diagnostic[name]
        bounds = {
            "guard_status": (1, 255),
            "subprocess_returncode": (-255, 255),
            "http_status": (100, 599),
            "errno": (1, 4095),
        }
        if isinstance(value, bool) or not isinstance(value, int) or not bounds[name][0] <= value <= bounds[name][1]:
            return fallback
        expected_field = {
            "system-exit": "guard_status",
            "subprocess": "subprocess_returncode",
            "http": "http_status",
            "os": "errno",
            "file-not-found": "errno",
            "permission": "errno",
            "timeout": "errno",
        }.get(exception_category)
        if name != expected_field:
            return fallback
        suffix = f"-{name}-{value}"
    canonical = json.dumps(diagnostic, sort_keys=True, separators=(",", ":"))
    if candidate != canonical:
        return fallback
    return f"{fallback}-stage-{stage}-{exception_category}{suffix}"


def _run_remote_json(target: Any, script: str) -> dict[str, Any]:
    result = subprocess.run(
        _remote_python_command(target),
        input=script,
        text=True,
        capture_output=True,
        timeout=45,
        check=False,
    )
    if result.returncode != 0:
        raise RecoveryError(_remote_failure_reason(result.returncode, result.stderr))
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RecoveryError("remote-readback-invalid") from exc
    if not isinstance(value, dict):
        raise RecoveryError("remote-readback-invalid")
    return value


def _existing_started_owner_proof_source() -> str:
    return '''
def existing_started_owner_proof(runtime, operation, expected_sha, env_file):
    from packages.application import business_data_deploy_protection as deploy
    from packages.application import business_data_maintenance_pause as pause
    owner = deploy.load(runtime)
    if owner is None or owner['phase'] != 'mutation_started':
        return None
    owner = deploy.require_owner(runtime, operation, expected_sha)
    state = pause.load_state(runtime)
    _systemd, quiet_reader = deploy._clients(runtime, env_file)
    current = quiet_reader()
    if current.get('quiet') is not True:
        raise RuntimeError('existing deploy owner requires fresh quiet proof')
    if current['controls'] != state['baseline']['controls']:
        raise RuntimeError('existing deploy owner controls changed during pause')
    # The deployed unit configuration may intentionally differ from the initial
    # pause. Bind its current exact configuration to the reviewed preview while
    # preserving the original owner, raw controls and pause baseline.
    units = {unit: {'configuration': pause._unit_fingerprint(value),
                    'enabled': value['is_enabled'], 'active': value['is_active']}
             for unit, value in sorted(current['units'].items())}
    if units.keys() != state['baseline']['units'].keys():
        raise RuntimeError('existing deploy owner unit inventory changed')
    changes = {unit: {'before': pause._unit_fingerprint(state['baseline']['units'][unit]),
                      'after': value['configuration']}
               for unit, value in units.items()
               if pause._unit_fingerprint(state['baseline']['units'][unit]) != value['configuration']}
    if deploy.require_owner(runtime, operation, expected_sha) != owner:
        raise RuntimeError('existing deploy owner changed during readback')
    return {'owner': owner, 'quiet': True, 'controls': current['controls'], 'units': units,
            'baseline_unit_changes': changes}
'''


def collect_existing_started_owner(target: Any, source: Mapping[str, Any]) -> dict[str, Any] | None:
    identity = _deploy_protection_identity(target, source)
    script = f'''import sys, json
from pathlib import Path
sys.path.insert(0, {identity['app_dir']!r})
{_existing_started_owner_proof_source()}
try:
    proof = existing_started_owner_proof(Path({identity['runtime_dir']!r}),
        {identity['operation']!r}, {identity['expected_sha']!r}, Path({identity['env_file']!r}))
except Exception:
    raise SystemExit(40)
print(json.dumps({{'existing_started_owner': proof}}, sort_keys=True))
'''
    result = _run_remote_json(target, script)
    if set(result) != {'existing_started_owner'} or (
        result['existing_started_owner'] is not None
        and not isinstance(result['existing_started_owner'], dict)
    ):
        raise RecoveryError('existing-started-owner-proof-invalid')
    return result['existing_started_owner']


def _finance_pilot_validator_source() -> str:
    """Return the exact validator embedded in the remote prestate program."""

    return """
def require_finance_pilot(flags, pilot_returncode, pilot_stdout, legacy_returncode, legacy_stdout, readonly_guard=None):
    expected = {name: {'main_process': '1', 'pilot_process': '1', 'pilot_source': '1'} for name in ('FINANCE_LIQUIDITY_ENABLED', 'FINANCE_LIQUIDITY_READ_ENABLED', 'FINANCE_LIQUIDITY_WRITE_ENABLED')}
    readonly = {name: dict(values) for name, values in expected.items()}
    readonly['FINANCE_LIQUIDITY_WRITE_ENABLED']['pilot_process'] = '0'
    if flags == expected and readonly_guard is None:
        write_mode = 'write_enabled'
    elif flags == readonly and readonly_guard is not None and readonly_guard.get('verified') is True:
        write_mode = 'readonly_intermediate'
    else:
        raise SystemExit(23)
    if write_mode == 'write_enabled' and any(
        str(values.get(source) or '').strip().strip('\"\\\'') != '1'
        for values in flags.values()
        for source in ('main_process', 'pilot_process', 'pilot_source')
    ):
        raise SystemExit(23)
    def properties(returncode, stdout, exit_code):
        if returncode != 0:
            raise SystemExit(exit_code)
        result = {}
        for line in stdout.splitlines():
            if not line or '=' not in line:
                raise SystemExit(exit_code)
            key, value = line.split('=', 1)
            result[key] = value
        return result
    pilot = properties(pilot_returncode, pilot_stdout, 24)
    if pilot != {'LoadState': 'loaded', 'UnitFileState': 'enabled', 'ActiveState': 'active', 'SubState': 'running'}:
        raise SystemExit(24)
    legacy = properties(legacy_returncode, legacy_stdout, 30)
    if legacy != {'LoadState': 'not-found', 'ActiveState': 'inactive', 'SubState': 'dead'}:
        raise SystemExit(30)
    return write_mode

def require_readonly_process_binding(cmdline, expected_cmdline, cwd, expected_cwd, process_env, expected_env):
    if cmdline != expected_cmdline or cwd != expected_cwd:
        raise SystemExit(32)
    if any(process_env.get(name) != expected_env[name] for name in ('FINANCE_LIQUIDITY_ORIGIN', 'FINANCE_LIQUIDITY_ACCESS_CONFIG')):
        raise SystemExit(32)
"""


def _prestate_script(target: Any, merge: str) -> str:
    services = sorted(
        unit.name
        for unit in target.managed_systemd_units
        if unit.enable and unit.name.endswith(".service")
    )
    pilot_env = (
        target.target_dir.rstrip("/")
        + "/artifacts/finance_liquidity_cash/pilot/finance-liquidity-pilot.env"
    )
    expected = {
        "merge": merge,
        "target_dir": target.target_dir.rstrip("/"),
        "service": target.service_name,
        "main_loopback": target.loopback_base_url.rstrip("/"),
        "services": services,
        "urls": [
            (getattr(target, "login_health_loopback_base_url", "") or target.loopback_base_url).rstrip("/") + "/login",
            target.public_base_url.rstrip("/") + "/login",
        ],
        "pilot_store": "/opt/wb-core-runtime/state/finance-liquidity-pilot/finance-liquidity-pilot.sqlite3",
        "pilot_dir": "/opt/wb-core-runtime/state/finance-liquidity-pilot",
        "pilot_unit": "wb-core-finance-liquidity-pilot.service",
        "pilot_cmdline": [
            "/usr/bin/python3", target.target_dir.rstrip("/") + "/apps/finance_liquidity_http.py",
            "--db", "/opt/wb-core-runtime/state/finance-liquidity-pilot/finance-liquidity-pilot.sqlite3",
            "--host", "127.0.0.1", "--port", "8767",
            "--runtime-dir", "/opt/wb-core-runtime/state",
        ],
        "pilot_env": pilot_env,
        "legacy_store": "/opt/wb-core-runtime/state/finance-liquidity/finance-liquidity.sqlite3",
        "legacy_dir": "/opt/wb-core-runtime/state/finance-liquidity",
        "legacy_unit": "wb-core-finance-liquidity.service",
        "finance_port": 8767,
        "finance_flags": list(FINANCE_FLAGS),
        "pilot_env_values": {
            "FINANCE_LIQUIDITY_ENABLED": "1",
            "FINANCE_LIQUIDITY_READ_ENABLED": "1",
            "FINANCE_LIQUIDITY_WRITE_ENABLED": "1",
            "FINANCE_LIQUIDITY_ORIGIN": "https://api.selleros.pro",
            "FINANCE_LIQUIDITY_ACCESS_CONFIG": pilot_env.rsplit("/", 1)[0]
            + "/finance-liquidity-pilot-access.json",
        },
        "readonly_env": FINANCE_READONLY_ENV,
        "readonly_dropin": FINANCE_READONLY_DROPIN,
        "readonly_env_sha256": FINANCE_READONLY_ENV_SHA256,
        "readonly_dropin_sha256": FINANCE_READONLY_DROPIN_SHA256,
    }
    finance_validator = _finance_pilot_validator_source()
    body = f"""
root = Path(e['target_dir'])
runtime_sha = (root / '.wb-core-runtime-sha').read_text(encoding='utf-8').strip()
metadata_raw = (root / '.wb-core-deploy.json').read_bytes()
metadata = json.loads(metadata_raw)
if runtime_sha != e['merge'] or metadata.get('commit') != e['merge']:
    raise SystemExit(20)
stage = 'services'
pid = subprocess.run(['systemctl','show','--property','MainPID','--value',e['service']], check=True, text=True, capture_output=True).stdout.strip()
pilot_pid = subprocess.run(['systemctl','show','--property','MainPID','--value',e['pilot_unit']], check=True, text=True, capture_output=True).stdout.strip()
if not pid.isdigit() or int(pid) <= 0 or not pilot_pid.isdigit() or int(pilot_pid) <= 0:
    raise SystemExit(21)
for service in e['services']:
    subprocess.run(['systemctl','is-active','--quiet',service], check=True)
main_port = urllib.parse.urlparse(e['main_loopback']).port
if not owned_loopback_listener(int(pid), main_port):
    raise SystemExit(21)
stage = 'health'
health = {{}}
for url in e['urls']:
    with urllib.request.urlopen(url, timeout=10) as response:
        health[url] = response.status
        if response.status != 200: raise SystemExit(22)
stage = 'process-env'
def finance_process_env(process_pid):
    values = {{}}
    for item in Path('/proc/' + process_pid + '/environ').read_bytes().split(b'\\0'):
        if b'=' in item:
            key, value = item.split(b'=', 1)
            decoded_key = key.decode(errors='replace')
            if decoded_key in e['finance_flags'] or decoded_key in ('FINANCE_LIQUIDITY_ORIGIN', 'FINANCE_LIQUIDITY_ACCESS_CONFIG'):
                values[decoded_key] = value.decode(errors='replace')
    return values
main_proc_env = finance_process_env(pid)
pilot_proc_env = finance_process_env(pilot_pid)
stage = 'pilot-env'
pilot_source = {{}}
for line in Path(e['pilot_env']).read_text(encoding='utf-8').splitlines():
    line=line.strip()
    if line and not line.startswith('#') and '=' in line:
        key,value=line.split('=',1)
        pilot_source[key.strip()]=value.strip().strip('"\\'')
if pilot_source != e['pilot_env_values']:
    raise SystemExit(29)
stage = 'finance'
flags = {{name: {{'main_process': main_proc_env.get(name), 'pilot_process': pilot_proc_env.get(name), 'pilot_source': pilot_source.get(name)}} for name in e['finance_flags']}}
pilot_unit = subprocess.run(['systemctl','show','--property=LoadState','--property=UnitFileState','--property=ActiveState','--property=SubState',e['pilot_unit']], text=True, capture_output=True)
legacy_unit = subprocess.run(['systemctl','show','--property=LoadState','--property=ActiveState','--property=SubState',e['legacy_unit']], text=True, capture_output=True)
def unit_environment_files(unit):
    unit_text = subprocess.run(['systemctl','cat',unit], check=True, text=True, capture_output=True).stdout
    return [line.strip().split('=', 1)[1].strip().lstrip('-') for line in unit_text.splitlines() if line.strip().startswith('EnvironmentFile=')]
for unit in (e['service'], e['pilot_unit']):
    if unit_environment_files(unit).count(e['pilot_env']) != 1:
        raise SystemExit(31)
pilot_store = Path(e['pilot_store'])
if (pilot_store.is_symlink() or not pilot_store.is_file() or pilot_store.resolve() != pilot_store or pilot_store.parent.is_symlink()):
    raise SystemExit(25)
if Path(e['legacy_store']).exists() or Path(e['legacy_dir']).exists():
    raise SystemExit(28)
readonly_guard = None
if flags['FINANCE_LIQUIDITY_WRITE_ENABLED']['pilot_process'] == '0':
    cmdline = [part.decode(errors='replace') for part in Path('/proc/' + pilot_pid + '/cmdline').read_bytes().split(b'\\0') if part]
    require_readonly_process_binding(cmdline, e['pilot_cmdline'], str(Path('/proc/' + pilot_pid + '/cwd').resolve()), e['target_dir'], pilot_proc_env, e['pilot_env_values'])
    guard_paths = ((Path(e['readonly_env']), e['readonly_env_sha256'], 0o600), (Path(e['readonly_dropin']), e['readonly_dropin_sha256'], 0o644))
    for guard_path, expected_sha, expected_mode in guard_paths:
        if guard_path.is_symlink() or not guard_path.is_file() or guard_path.resolve() != guard_path:
            raise SystemExit(32)
        guard_stat = guard_path.stat()
        if guard_stat.st_uid != 0 or guard_stat.st_gid != 0 or stat.S_IMODE(guard_stat.st_mode) != expected_mode:
            raise SystemExit(32)
        if hashlib.sha256(guard_path.read_bytes()).hexdigest() != expected_sha:
            raise SystemExit(32)
    expected_files = ['/opt/wb-ai/.env', e['pilot_env'], e['readonly_env']]
    if unit_environment_files(e['pilot_unit']) != expected_files:
        raise SystemExit(32)
    dropins = subprocess.run(['systemctl','show','--property=DropInPaths','--value',e['pilot_unit']], check=True, text=True, capture_output=True).stdout.strip()
    if dropins != e['readonly_dropin']:
        raise SystemExit(32)
    effective_files = subprocess.run(['systemctl','show','--property=EnvironmentFiles','--value',e['pilot_unit']], check=True, text=True, capture_output=True).stdout.splitlines()
    if [line.split(' (ignore_errors=', 1)[0] for line in effective_files] != expected_files:
        raise SystemExit(32)
    access_path = Path(e['pilot_env_values']['FINANCE_LIQUIDITY_ACCESS_CONFIG'])
    if access_path.is_symlink() or not access_path.is_file() or access_path.resolve() != access_path:
        raise SystemExit(32)
    expected_access = {{'contract_version':'finance_liquidity_bootstrap_access_v1','enabled':True,'username':'owner','capability':'finance_admin','instance_label':'ТЕСТОВАЯ БАЗА · ИЗОЛИРОВАННЫЕ ДАННЫЕ','store_id':'finance-liquidity-pilot','store_path':e['pilot_store'],'mode':'isolated_test'}}
    if json.loads(access_path.read_text(encoding='utf-8')) != expected_access:
        raise SystemExit(32)
    database = sqlite3.connect('file:' + urllib.parse.quote(str(pilot_store), safe='/') + '?mode=ro', uri=True)
    try:
        database.execute('PRAGMA query_only=ON')
        if database.execute('PRAGMA query_only').fetchone() != (1,) or database.execute('SELECT schema_version FROM finance_liquidity_schema_meta WHERE singleton=1').fetchone() != (3,):
            raise SystemExit(32)
    finally:
        database.close()
    readonly_guard = {{'verified':True,'env_sha256':e['readonly_env_sha256'],'dropin_sha256':e['readonly_dropin_sha256'],'schema_version':3,'store_mode':'isolated_test'}}
elif Path(e['readonly_env']).exists() or Path(e['readonly_dropin']).exists():
    raise SystemExit(32)
write_mode = require_finance_pilot(flags, pilot_unit.returncode, pilot_unit.stdout, legacy_unit.returncode, legacy_unit.stdout, readonly_guard)
stage = 'nginx'
nginx = subprocess.run(['nginx','-T'], text=True, capture_output=True)
if nginx.returncode != 0:
    raise SystemExit(26)
for route in ('/finance/', '/v1/finance/'):
    pattern = (r'location\\s+\\^~\\s+' + re.escape(route) + r'\\s*' + re.escape(chr(123)) + r'[^' + re.escape(chr(125)) + r']*?proxy_pass\\s+http://127\\.0\\.0\\.1:' + str(e['finance_port']) + r';')
    if len(re.findall(pattern, nginx.stdout, re.DOTALL)) != 1:
        raise SystemExit(26)
stage = 'ss'
listeners = subprocess.run(['ss','-ltn'], check=True, text=True, capture_output=True).stdout
bound = [line.split()[3] for line in listeners.splitlines()[1:] if len(line.split()) >= 4 and line.split()[3].rsplit(':',1)[-1] == str(e['finance_port'])]
if bound != ['127.0.0.1:' + str(e['finance_port'])]:
    raise SystemExit(27)
print(json.dumps({{
  'runtime_sha':runtime_sha,
  'metadata':metadata,
  'metadata_sha256':hashlib.sha256(metadata_raw).hexdigest(),
  'main_pid':int(pid),
  'pilot_pid':int(pilot_pid),
  'services':e['services'],
  'health':health,
  'finance_pilot':{{'flags':flags,'write_mode':write_mode,'readonly_guard':readonly_guard,'unit_active':True,'environment_bound':True,'store_present':True,'routes_bound':True,'loopback_listener':True,'legacy_unisolated_absent':True}},
}}, sort_keys=True))
"""
    return f"""
import hashlib, json, os, re, sqlite3, stat, subprocess, sys, urllib.error, urllib.parse, urllib.request
from pathlib import Path
{finance_validator}
{remote_source()}
e = {expected!r}
stage = 'metadata'
try:
{textwrap.indent(body.strip(), '    ')}
except BaseException as exc:
    if isinstance(exc, SystemExit):
        category = 'system-exit'
    elif isinstance(exc, subprocess.CalledProcessError):
        category = 'subprocess'
    elif isinstance(exc, urllib.error.HTTPError):
        category = 'http'
    elif isinstance(exc, urllib.error.URLError):
        category = 'url'
    elif isinstance(exc, json.JSONDecodeError):
        category = 'json'
    elif isinstance(exc, FileNotFoundError):
        category = 'file-not-found'
    elif isinstance(exc, PermissionError):
        category = 'permission'
    elif isinstance(exc, TimeoutError):
        category = 'timeout'
    elif isinstance(exc, OSError):
        category = 'os'
    else:
        category = 'generic'
    diagnostic = {{'schema': {REMOTE_DIAGNOSTIC_SCHEMA!r}, 'stage': stage, 'exception_category': category}}
    if isinstance(exc, SystemExit) and isinstance(exc.code, int):
        diagnostic['guard_status'] = exc.code
    elif isinstance(exc, subprocess.CalledProcessError):
        diagnostic['subprocess_returncode'] = int(exc.returncode)
    elif isinstance(exc, urllib.error.HTTPError):
        diagnostic['http_status'] = int(exc.code)
    elif isinstance(exc, OSError) and isinstance(exc.errno, int):
        diagnostic['errno'] = exc.errno
    print(json.dumps(diagnostic, sort_keys=True, separators=(',', ':')), file=sys.stderr)
    if isinstance(exc, SystemExit) and isinstance(exc.code, int):
        raise
    raise SystemExit(1)
"""

def _selective_b9_diff_proof() -> dict[str, Any]:
    allowed = {
        "apps/sheet_vitrina_v1_buyout_confirmation_recovery.py", "apps/sheet_vitrina_v1_buyout_confirmation_recovery_smoke.py",
        "apps/sheet_vitrina_v1_buyout_percent_smoke.py", "ci/checks.json", "ci/post_merge_release_recovery.py",
        "ci/post_merge_release_recovery_smoke.py", "docs/modules/08_MODULE__SALES_FUNNEL_HISTORY_BLOCK.md",
        "packages/application/calculation_parameters_v4.py", "packages/application/sheet_vitrina_v1_buyout_percent.py",
    }
    paths = sorted(filter(None, _git(["diff", "--name-only", f"{EXPECTED_SELECTIVE_PREVIOUS_DEPLOYED_SHA}..{EXPECTED_SELECTIVE_MERGE_SHA}"]).stdout.splitlines()))
    if set(paths) != allowed:
        raise RecoveryError("selective-b9-diff-not-exact")
    immutable = ("apps/wb_autoanswers", "packages/application/wb_autoanswers", "packages/adapters/wb_autoanswers",
                 "packages/node/wb_autoanswers", "artifacts/registry_upload_http_entrypoint/systemd/",
                 "apps/registry_upload_http_entrypoint_hosted_runtime.py",
                 "artifacts/registry_upload_http_entrypoint/input/hosted_runtime_target__europe_api.json",
                 "artifacts/registry_upload_http_entrypoint/nginx/public_route_allowlist.json")
    changed = [path for path in paths if path.startswith(immutable)]
    if changed:
        raise RecoveryError("selective-b9-immutable-closure-changed")
    return {"base_sha": EXPECTED_SELECTIVE_PREVIOUS_DEPLOYED_SHA, "merge_sha": EXPECTED_SELECTIVE_MERGE_SHA,
            "paths_sha256": digest(canonical_bytes(paths)), "immutable_paths_changed": changed}


def _selective_live_contract_script(target: Any, *, merge: str = EXPECTED_SELECTIVE_MERGE_SHA, installed_unit_blobs=None, autoanswers_timer_state="enabled") -> str:
    # Commands are read-only: file hashes, stable unit metadata, installed versions, and nginx config.
    prefixes = ("apps/wb_autoanswers", "packages/application/wb_autoanswers", "packages/adapters/wb_autoanswers", "packages/node/wb_autoanswers", "artifacts/registry_upload_http_entrypoint/systemd/")
    direct = ("apps/registry_upload_http_entrypoint_hosted_runtime.py", "apps/change_registry_observer.py", "artifacts/registry_upload_http_entrypoint/input/hosted_runtime_target__europe_api.json", "artifacts/registry_upload_http_entrypoint/nginx/public_route_allowlist.json")
    files = sorted(set(filter(None, _git(["ls-tree", "-r", "--name-only", merge, "--", *prefixes, *direct]).stdout.splitlines())) | set(direct))
    expected = {"files": files, "units": [unit.name for unit in target.managed_systemd_units],
                "autoanswers_units": ["wb-core-autoanswers-worker.service", "wb-core-autoanswers-worker.timer", "wb-core-autoanswers-readonly-sync.service", "wb-core-autoanswers-readonly-sync.timer"]}
    blobs = {path: _git(["rev-parse", f"{merge}:{path}"]).stdout.strip() for path in expected["files"]}
    return f'''import hashlib,json,subprocess
from importlib.metadata import version
from pathlib import Path
e={{"target":{target.target_dir!r},"unit_dir":{target.systemd_unit_directory!r},"blobs":{blobs!r},"units":{expected["units"]!r},"autoanswers_units":{expected["autoanswers_units"]!r},"installed_unit_blobs":{(installed_unit_blobs or {})!r}}}
def h(path): return subprocess.run(["git","hash-object",str(path)],check=True,text=True,capture_output=True).stdout.strip()
for rel,want in e["blobs"].items():
 p=Path(e["target"])/rel
 if not p.is_file() or h(p)!=want: raise SystemExit(41)
units={{}}
installed_blobs={{}}
for name in e["units"]:
 p=Path(e["unit_dir"])/name
 rel="artifacts/registry_upload_http_entrypoint/systemd/"+name
 if not p.is_file(): raise SystemExit(42)
 installed_blobs[name]=h(p)
 if installed_blobs[name] not in e["installed_unit_blobs"].get(name,[e["blobs"].get(rel)]): raise SystemExit(42)
 if "@." in name:
  units[name]="template-file-hash-verified"
  continue
 props=subprocess.run(["systemctl","show",name,"--property=LoadState,UnitFileState,FragmentPath,DropInPaths","--no-page"],check=True,text=True,capture_output=True).stdout
 values={{line.split("=",1)[0]:line.split("=",1)[1] for line in props.splitlines() if "=" in line}}
 if name in e["autoanswers_units"] and values.get("DropInPaths", ""): raise SystemExit(44)
 units[name]=props
stable={{}}
expected_states={{"wb-core-autoanswers-worker.service":"static","wb-core-autoanswers-readonly-sync.service":"static","wb-core-autoanswers-worker.timer":{autoanswers_timer_state!r},"wb-core-autoanswers-readonly-sync.timer":{autoanswers_timer_state!r}}}
for name in e["autoanswers_units"]:
 values={{line.split("=",1)[0]:line.split("=",1)[1] for line in units[name].splitlines() if "=" in line}}
 if values.get("DropInPaths", "") or values.get("UnitFileState") != expected_states[name]: raise SystemExit(45)
 stable[name]={{"load_state":values.get("LoadState"),"unit_file_state":values.get("UnitFileState"),"fragment_path":values.get("FragmentPath"),"drop_in_paths":values.get("DropInPaths","")}}
versions={{"system":subprocess.run(["python3","-c","from importlib.metadata import version; print(*(version(x) for x in ('apsw','openpyxl','xlrd','playwright','pypdf','reportlab')))"],check=True,text=True,capture_output=True).stdout.strip(),"web_bot":subprocess.run(["/opt/wb-web-bot/venv/bin/python","-c","from importlib.metadata import version; print(version('playwright'),version('psycopg2-binary'))"],check=True,text=True,capture_output=True).stdout.strip(),"wb_ai":subprocess.run(["/opt/wb-ai/venv/bin/python","-c","from importlib.metadata import version; print(*(version(x) for x in ('fastapi','uvicorn','psycopg2-binary','requests')))"],check=True,text=True,capture_output=True).stdout.strip(),"node":subprocess.run(["node","--version"],check=True,text=True,capture_output=True).stdout.strip(),"npm":subprocess.run(["npm","--version"],check=True,text=True,capture_output=True).stdout.strip()}}
expected_versions={{"system":"3.53.4.0 3.1.5 2.0.1 1.58.0 6.4.1 4.4.5","web_bot":"1.58.0 2.9.11","wb_ai":"0.129.1 0.41.0 2.9.11 2.32.5","node":"v22.21.1","npm":"10.9.4"}}
if versions != expected_versions: raise SystemExit(43)
nginx=subprocess.run(["nginx","-T"],check=True,text=True,capture_output=True).stdout.encode()
print(json.dumps({{"installed_unit_contract":units,"installed_unit_blob_hashes":installed_blobs,"stable_autoanswers_units":stable,"dependency_versions":versions,"nginx_sha256":hashlib.sha256(nginx).hexdigest()}},sort_keys=True))'''


def _predependency_diff_proof(release_run_id=PREDEPENDENCY_RELEASE_RUN_ID) -> dict[str, Any]:
    """The prior successful runtime already owns this unchanged dependency closure."""
    profile = _predependency_profile(release_run_id)
    previous, merge = profile["previous_receipt"]["deployed_sha"], profile["receipt"]["merge_sha"]
    paths = sorted(filter(None, _git(["diff", "--name-only", f"{previous}..{merge}"]).stdout.splitlines()))
    deploy_source = _git(["show", f"{merge}:apps/registry_upload_http_entrypoint_hosted_runtime.py"]).stdout
    lines = deploy_source.splitlines()
    first, final = profile["first_storage_line"], profile["final_storage_line"]
    if (len(lines) < final or lines[first-1].strip() != 'run_stage("root-storage-status", root_storage_commands["status"])'
            or lines[first].strip() != 'run_stage("dependencies", seller_recovery_os_dependencies_command)'
            or lines[final-1].strip() != 'run_stage("root-storage-status", root_storage_commands["status"])'):
        raise RecoveryError("predependency-exact-source-phase-invalid")
    if release_run_id == BUYER_CHROME_RELEASE_RUN_ID:
        if lines[profile['buyer_deploy_line']-1].strip() != 'run_stage("dependencies", buyer_chrome_install_command)':
            raise RecoveryError("buyer-chrome-exact-source-phase-invalid")
        browser_source = _git(["show", f"{merge}:apps/wb_buyer_chrome_runtime.py"]).stdout
        browser_lines = browser_source.splitlines()
        guard = profile['buyer_guard_line']
        if (browser_lines[guard-1].strip() != 'raise RuntimeError("root storage reserve would be breached")'
                or browser_lines[guard-2].strip() != 'if _available(Path("/")) < _root_reserve() + (0 if _verified_package(PACKAGE) else PACKAGE_BYTES):'
                or browser_lines[guard+2].strip() != 'ROOT.mkdir(mode=0o755, parents=True, exist_ok=True)'):
            raise RecoveryError("buyer-chrome-exact-initial-guard-invalid")
    protected_prefixes = ("packages/node/", "artifacts/registry_upload_http_entrypoint/systemd/",
                          "artifacts/registry_upload_http_entrypoint/nginx/", "artifacts/finance_liquidity_cash/pilot/")
    protected_direct = set(RUNTIME_GUARD_PATHS) | {"package.json", "package-lock.json", "pyproject.toml", "uv.lock", "requirements.txt", "apps/wb_buyer_chrome_runtime.py"}
    changed = [path for path in paths if path.startswith(protected_prefixes) or path in protected_direct
               or Path(path).name.startswith("requirements") or Path(path).name in {"package.json", "package-lock.json", "pyproject.toml", "uv.lock"}]
    for path, transition in profile["unit_transitions"].items():
        if (path not in changed or _git(["rev-parse", f"{previous}:{path}"]).stdout.strip() != transition["before"]
                or _git(["rev-parse", f"{merge}:{path}"]).stdout.strip() != transition["after"]):
            raise RecoveryError("predependency-unit-transition-not-exact")
        changed.remove(path)
    if changed:
        raise RecoveryError("predependency-dependency-or-deploy-contract-changed")
    return {"previous_deployed_sha": previous, "target_merge_sha": merge,
            "paths_sha256": digest(canonical_bytes(paths)), "protected_paths_changed": [],
            "deploy_source_sha256": digest(deploy_source.encode()), "failed_source_line": first, "reviewed_unit_transitions": profile["unit_transitions"]}


def _buyer_chrome_native_validator_source() -> str:
    """Read-only installed closure proof; never calls any browser/profile installer."""
    return r'''
def require_buyer_chrome_reserve(policy, filesystem):
    threshold = int(policy['thresholds_bytes']['normal_available'])
    # Exact unchanged policy, rather than an exception to its hard reserve.
    if threshold != 25 * 1024**3 or filesystem.f_bavail * filesystem.f_frsize < threshold:
        raise RuntimeError('buyer-chrome-normal-root-reserve-unavailable')
    return threshold


def verify_installed_buyer_chrome(app):
    import hashlib, json, os, pwd, stat, subprocess, tarfile
    from pathlib import Path, PurePosixPath
    policy = json.loads((app / 'artifacts/registry_upload_http_entrypoint/root_storage_policy_v1.json').read_text())
    reserve = require_buyer_chrome_reserve(policy, os.statvfs('/'))
    root = Path('/opt/wb-core-runtime/wb-buyer-chrome')
    runtime = Path('/dev/shm/wb-buyer-chrome-154.0.8037.57-1')
    package = root / 'google-chrome-stable_154.0.8037.57-1_amd64.deb'
    sandbox = root / 'chrome-sandbox'
    expected = '66c0645f6a19871bab2844b8537c11a0db2e7d3bea8ef85a1c7cb52a54e65a3e'
    def file_hash(path):
        value = hashlib.sha256()
        with path.open('rb') as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b''): value.update(block)
        return value.hexdigest()
    for directory in (root, runtime):
        if directory.is_symlink() or not directory.is_dir() or directory.stat().st_uid != 0 or stat.S_IMODE(directory.stat().st_mode) != 0o755:
            raise RuntimeError('buyer-chrome-runtime-directory-invalid')
    if package.is_symlink() or not package.is_file() or package.stat().st_uid != 0 or package.stat().st_mode & 0o022 or package.stat().st_size != 142114088 or file_hash(package) != expected:
        raise RuntimeError('buyer-chrome-installed-package-invalid')
    identity = subprocess.run(['dpkg-deb', '--field', str(package), 'Package', 'Version'], check=True, text=True, capture_output=True).stdout
    if dict(line.split(': ', 1) for line in identity.splitlines() if ': ' in line) != {'Package': 'google-chrome-stable', 'Version': '154.0.8037.57-1'}:
        raise RuntimeError('buyer-chrome-installed-package-identity-invalid')
    if sandbox.is_symlink() or not sandbox.is_file() or sandbox.stat().st_uid != 0 or sandbox.stat().st_gid != 0 or stat.S_IMODE(sandbox.stat().st_mode) != 0o4755:
        raise RuntimeError('buyer-chrome-installed-sandbox-invalid')
    marker = runtime / '.package-sha256'
    if marker.is_symlink() or marker.read_text(encoding='ascii') != expected:
        raise RuntimeError('buyer-chrome-runtime-marker-invalid')
    # Stream the verified deb's payload without extracting or creating files.
    # Every packaged regular file is checked, including the external sandbox.
    inventory = []
    with subprocess.Popen(['dpkg-deb', '--fsys-tarfile', str(package)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        with tarfile.open(fileobj=process.stdout, mode='r|') as archive:
            for member in archive:
                rel = PurePosixPath(member.name)
                if rel.is_absolute() or '..' in rel.parts:
                    raise RuntimeError('buyer-chrome-package-path-invalid')
                path = runtime.joinpath(*rel.parts)
                if member.name.lstrip('./') == 'opt/google/chrome/chrome-sandbox':
                    if not path.is_symlink() or os.readlink(path) != str(sandbox):
                        raise RuntimeError('buyer-chrome-runtime-sandbox-link-invalid')
                    path = sandbox
                if member.isfile():
                    if path.is_symlink() or not path.is_file() or path.stat().st_size != member.size or path.stat().st_uid != 0 or path.stat().st_mode & 0o022:
                        raise RuntimeError('buyer-chrome-runtime-file-invalid')
                    payload = archive.extractfile(member)
                    value = hashlib.sha256()
                    for block in iter(lambda: payload.read(1024 * 1024), b''): value.update(block)
                    sha = value.hexdigest()
                    if file_hash(path) != sha:
                        raise RuntimeError('buyer-chrome-runtime-file-checksum-invalid')
                    inventory.append((str(rel), sha))
                elif member.isdir():
                    if path.is_symlink() or not path.is_dir() or path.stat().st_uid != 0 or path.stat().st_mode & 0o022:
                        raise RuntimeError('buyer-chrome-runtime-directory-invalid')
                elif member.issym():
                    if not path.is_symlink() or os.readlink(path) != member.linkname:
                        raise RuntimeError('buyer-chrome-runtime-link-invalid')
                elif member.islnk():
                    target = PurePosixPath(member.linkname)
                    if target.is_absolute() or '..' in target.parts or path.is_symlink() or not os.path.samefile(path, runtime.joinpath(*target.parts)):
                        raise RuntimeError('buyer-chrome-runtime-hardlink-invalid')
                else:
                    raise RuntimeError('buyer-chrome-package-entry-unsupported')
        if process.wait(timeout=15) != 0:
            raise RuntimeError('buyer-chrome-package-payload-unavailable')
    chrome = runtime / 'opt/google/chrome/chrome'
    if not os.access(chrome, os.X_OK) or not inventory or 'not found' in subprocess.run(['ldd', str(chrome)], check=True, text=True, capture_output=True).stdout:
        raise RuntimeError('buyer-chrome-runtime-executable-invalid')
    user = pwd.getpwnam('wbchab')
    if user.pw_uid == 0 or user.pw_shell != '/usr/sbin/nologin' or user.pw_dir != '/nonexistent':
        raise RuntimeError('buyer-chrome-private-user-invalid')
    private = []
    for directory in (Path('/opt/wb-core-runtime/wb_buyer_chrome_profile'), Path('/opt/wb-core-runtime/wb_buyer_chrome_auth_state')):
        if directory.is_symlink() or not directory.is_dir() or directory.stat().st_uid != user.pw_uid or directory.stat().st_gid != user.pw_gid or stat.S_IMODE(directory.stat().st_mode) != 0o700:
            raise RuntimeError('buyer-chrome-private-directory-invalid')
        for parent, directories, files in os.walk(directory, followlinks=False):
            for name in directories + files:
                if os.lstat(Path(parent) / name).st_uid not in {0, user.pw_uid}:
                    raise RuntimeError('buyer-chrome-private-entry-owner-invalid')
        private.append({'path': str(directory), 'uid': directory.stat().st_uid, 'mode': 0o700})
    for process in Path('/proc').iterdir():
        try:
            if process.name.isdigit() and process.stat().st_uid == user.pw_uid:
                raise RuntimeError('buyer-chrome-private-runner-active')
        except (FileNotFoundError, ProcessLookupError):
            continue
    for unit in ('wbc0081-chrome-pipe.service', 'wbc0081-chrome-restart.service', 'wbc0081-chrome-ab.service'):
        result = subprocess.run(['systemctl', 'show', unit, '--property=LoadState,ActiveState'], text=True, capture_output=True)
        values = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
        if (values.get('ActiveState') not in {'inactive', 'failed'}
                or values.get('LoadState') not in {'loaded', 'not-found'}
                or result.returncode != 0 and values.get('LoadState') != 'not-found'):
            raise RuntimeError('buyer-chrome-pilot-not-idle')
    require_buyer_chrome_reserve(policy, os.statvfs('/'))
    return {'package_sha256': expected, 'runtime_inventory_sha256': hashlib.sha256(json.dumps(inventory, sort_keys=True).encode()).hexdigest(),
            'sandbox_uid': 0, 'sandbox_mode': 0o4755, 'private': private,
            'normal_root_reserve_bytes': reserve, 'root_device': os.stat('/').st_dev, 'runner_idle': True}
'''


def _predependency_live_contract_script(target: Any, *, merge=PREDEPENDENCY_PROFILE["merge_sha"], require_complete=False) -> str:
    profile = _predependency_profile_for_merge(merge)
    allowed = {Path(path).name: [transition["after"]] + ([] if require_complete else [transition["before"]])
               for path, transition in profile["unit_transitions"].items()}
    source = _selective_live_contract_script(target, merge=merge, installed_unit_blobs=allowed,
        autoanswers_timer_state=profile["autoanswers_timer_state"])
    # Reuse the already-reviewed installed Python/Node/unit/Finance-independent
    # probe, adding the immutable npm dependency closure and required OS tools.
    extra = """
for tool in ('ffmpeg', 'zstd', 'psql', 'xvfb-run', 'Xvfb', 'x11vnc', 'websockify', 'openbox'):
    subprocess.run(['sh', '-c', 'command -v ' + tool], check=True, text=True, capture_output=True)
subprocess.run(['systemctl', 'is-active', '--quiet', 'postgresql'], check=True)
if not Path('/usr/share/novnc').is_dir(): raise SystemExit(47)
browsers = [Path('/root/.cache/ms-playwright/chromium_headless_shell-1208/chrome-headless-shell-linux64/chrome-headless-shell'),
            Path('/dev/shm/wb-buyer-chrome-154.0.8037.57-1/opt/google/chrome/chrome')]
for browser in browsers:
    if not browser.is_file(): raise SystemExit(48)
    libraries = subprocess.run(['ldd', str(browser)], check=True, text=True, capture_output=True).stdout
    if 'not found' in libraries: raise SystemExit(49)
chrome_package = Path('/opt/wb-core-runtime/wb-buyer-chrome/google-chrome-stable_154.0.8037.57-1_amd64.deb')
if not chrome_package.is_file() or chrome_package.stat().st_size != 142114088: raise SystemExit(50)
sha = hashlib.sha256()
with chrome_package.open('rb') as handle:
    for block in iter(lambda: handle.read(1024 * 1024), b''): sha.update(block)
if sha.hexdigest() != '66c0645f6a19871bab2844b8537c11a0db2e7d3bea8ef85a1c7cb52a54e65a3e': raise SystemExit(51)
versions['browser_contract'] = {'playwright_revision': '1208', 'buyer_chrome': '154.0.8037.57-1', 'libraries_available': True, 'buyer_package_sha256': sha.hexdigest()}
package = Path(e['target']) / 'packages/node/wb_autoanswers_v1_4_2/make_mvp'
modules = None
if (package / 'node_modules').exists():
    modules = subprocess.run(['node', '-e', "require('ajv');require('ajv-formats');console.log(require('ajv/package.json').version,require('ajv-formats/package.json').version)"], cwd=package, check=True, text=True, capture_output=True).stdout.strip()
    if modules != '8.17.1 3.0.1': raise SystemExit(46)
versions['npm_modules'] = {'installed': modules is not None, 'versions': modules}

"""
    if profile["autoanswers_timer_state"] == "disabled":
        extra += f"""
import sys
sys.path.insert(0,e['target'])
from packages.application import business_data_deploy_protection as deploy
runtime=Path(e['target']).parent/'state'
owner=deploy.load(runtime)
if (not owner or owner['operation_id']!={profile['receipt']['operation_id']!r}
        or owner['expected_sha']!={merge!r}
        or owner['phase'] not in {(['mutation_started','complete'] if require_complete else ['mutation_started'])!r}):
    raise SystemExit(52)
state=deploy._binding(runtime,owner)
_systemd,quiet_reader=deploy._clients(runtime,{target.environment_file!r})
quiet=quiet_reader()
if quiet.get('quiet') is not True or quiet['controls']!=state['baseline']['controls']:
    raise SystemExit(53)
versions['held_owner']={{key:owner[key] for key in ('operation_id','expected_sha','window_id','baseline_fingerprint')}}
versions['held_owner']['quiet']=True
"""
    if merge == BUYER_CHROME_PROFILE['receipt']['merge_sha']:
        policy_rel = "artifacts/registry_upload_http_entrypoint/root_storage_policy_v1.json"
        chrome_rel = "apps/wb_buyer_chrome_runtime.py"
        expected_blobs = {path: _git(["rev-parse", f"{merge}:{path}"]).stdout.strip()
                          for path in (policy_rel, chrome_rel)}
        extra += "\n" + _buyer_chrome_native_validator_source() + "\n"
        extra += f"""
for rel, expected_blob in {expected_blobs!r}.items():
    if h(Path(e['target']) / rel) != expected_blob: raise SystemExit(54)
versions['installed_buyer_chrome'] = verify_installed_buyer_chrome(Path(e['target']))
"""
    # Keep one final JSON object; SSH version probes never execute application
    # code or package installers and disclose no credentials/process secrets.
    marker = 'print(json.dumps('
    pos = source.rindex(marker)
    return source[:pos] + extra + source[pos:]


def collect_prestate(target: Any, merge: str, *, require_incomplete: bool, case: RecoveryCase = RecoveryCase.STORAGE_TAIL) -> dict[str, Any]:
    state = _run_remote_json(target, _prestate_script(target, merge))
    complete = state.get("metadata", {}).get("deployment_complete")
    if require_incomplete and complete is not False:
        raise RecoveryError("target-marker-not-incomplete")
    if not require_incomplete and complete is not True:
        raise RecoveryError("target-marker-not-complete")
    if case is RecoveryCase.SELECTIVE_B9_ACTIVATION:
        state["selective_live_contract"] = _run_remote_json(target, _selective_live_contract_script(target))
    if unchanged_dependency_tail_case(case):
        if target.target_id != "wb_core_eu_hosted_runtime_active":
            raise RecoveryError("predependency-target-not-exact")
        state["predependency_live_contract"] = _run_remote_json(target, _predependency_live_contract_script(target, merge=merge, require_complete=not require_incomplete))
        if not require_incomplete and state["predependency_live_contract"]["dependency_versions"]["npm_modules"] != {"installed": True, "versions": "8.17.1 3.0.1"}:
            raise RecoveryError("predependency-complete-npm-closure-missing")
    return state


def _sqlite_activation_failure_script(expected: Mapping[str, Any]) -> str:
    """Remote read-only unit, journal, and canonical operational-store guards."""
    return "import hashlib, json, re, sqlite3, subprocess, urllib.parse\nfrom datetime import datetime\nfrom pathlib import Path\n" + \
        "e = json.loads(" + repr(json.dumps(expected, sort_keys=True)) + ")\n" + textwrap.dedent("""
        def command(*args):
            return subprocess.run(args, check=True, text=True, capture_output=True, timeout=15).stdout
        raw = command('systemctl', 'show', e['unit'], '--property=Result,ExecMainCode,ExecMainStatus,ActiveState,SubState,InvocationID', '--no-pager')
        state = dict(line.split('=', 1) for line in raw.splitlines() if '=' in line)
        invocation = state.get('InvocationID', '')
        if (state.get('Result') != 'exit-code' or state.get('ExecMainCode') != '1'
                or state.get('ExecMainStatus') != '1' or state.get('ActiveState') != 'failed'
                or not re.fullmatch(r'[0-9a-f]{32}', invocation)
                or (e.get('invocation_id') is not None and invocation != e['invocation_id'])):
            raise SystemExit(40)
        lines = command('journalctl', '_SYSTEMD_INVOCATION_ID=' + invocation, '-o', 'json', '--no-pager').splitlines()
        records = [json.loads(line) for line in lines]
        records = [record for record in records if record.get('_SYSTEMD_UNIT') == e['unit']]
        if not records or any(record.get('_SYSTEMD_INVOCATION_ID') != invocation for record in records):
            raise SystemExit(41)
        start = datetime.fromisoformat(e['started_at'].replace('Z', '+00:00')).timestamp() * 1000000
        end = datetime.fromisoformat(e['completed_at'].replace('Z', '+00:00')).timestamp() * 1000000
        if start >= end:
            raise SystemExit(42)
        observed = []
        for record in records:
            stamp = int(record['__REALTIME_TIMESTAMP'])
            if not start - 10000000 <= stamp <= end + 10000000:
                raise SystemExit(43)
            try:
                message = json.loads(record['MESSAGE'])
            except (ValueError, TypeError, KeyError):
                continue
            observed.append((record.get('_PID'), stamp, message))
        exhausted = [(pid, stamp) for pid, stamp, value in observed
                     if value.get('event') == 'sqlite_contention_exhausted'
                     and value.get('phase') == 'commit' and value.get('exhausted') is True
                     and value.get('owner') == 'change_registry_observer.py']
        failed = [(pid, stamp) for pid, stamp, value in observed
                  if value.get('status') == 'failed' and value.get('error_code') == 'SQLiteContentionExhausted']
        if len(exhausted) != 1 or len(failed) != 1 or exhausted[0][0] != failed[0][0] or exhausted[0][1] > failed[0][1]:
            raise SystemExit(44)
        root = Path(e['runtime_dir']).resolve(strict=True)
        manifest_raw = (root / 'storage_generation_manifest.json').read_bytes()
        manifest = json.loads(manifest_raw)
        relative = Path(manifest['operational']['relative_path'])
        path = (root / relative).resolve(strict=True)
        if relative.is_absolute() or not path.is_relative_to(root) or path.is_symlink():
            raise SystemExit(45)
        identity = path.stat()
        conn = sqlite3.connect('file:' + urllib.parse.quote(str(path), safe='/') + '?mode=ro', uri=True, timeout=3)
        try:
            conn.execute('PRAGMA query_only=ON')
            if conn.execute('PRAGMA query_only').fetchone() != (1,):
                raise SystemExit(46)
            counts = [conn.execute('SELECT COUNT(*) FROM ' + table + ' WHERE job_id=?', (e['job_id'],)).fetchone()[0]
                      for table in ('change_registry_observer_jobs', 'change_registry_observer_job_events')]
            lease_count = conn.execute('SELECT COUNT(*) FROM change_registry_observer_leases WHERE owner_job_id=?', (e['job_id'],)).fetchone()[0]
            if counts != [0, 0] or lease_count != 0:
                raise SystemExit(47)
        finally:
            conn.close()
        print(json.dumps({'unit': e['unit'], 'invocation_id': invocation, 'commit_failure_at_us': exhausted[0][1],
                          'job_id': e['job_id'], 'job_rows': 0, 'event_rows': 0, 'owned_leases': 0,
                          'manifest_sha256': hashlib.sha256(manifest_raw).hexdigest(),
                          'operational_relative_path': str(relative),
                          'operational_device': identity.st_dev, 'operational_inode': identity.st_ino}, sort_keys=True))
        """)


def collect_sqlite_activation_failure(
    target: Any, failure: Mapping[str, Any], release_run_id: int = EXPECTED_ACTIVATION_RELEASE_RUN_ID,
) -> dict[str, Any]:
    """Read-only proof that the exact failed unit never admitted its activation job."""
    profile = _sqlite_activation_profile(release_run_id)
    merge = profile["merge_sha"]
    unit = f"wb-core-change-registry-activation@{merge}.service"
    if failure.get("unit") != unit or failure.get("stage") != "change-registry-activation":
        raise RecoveryError("sqlite-activation-failure-binding-invalid")
    expected = {
        "unit": unit,
        "invocation_id": profile.get("invocation_id"),
        "job_id": f"crjob_activation_{merge}",
        "runtime_dir": str(target.runtime_env.get("REGISTRY_UPLOAD_RUNTIME_DIR") or ""),
        "started_at": failure.get("job_started_at"),
        "completed_at": failure.get("job_completed_at"),
    }
    if expected["runtime_dir"] != "/opt/wb-core-runtime/state":
        raise RecoveryError("sqlite-activation-runtime-dir-invalid")
    proof = _run_remote_json(target, _sqlite_activation_failure_script(expected))
    if (proof.get("unit") != unit or proof.get("job_id") != expected["job_id"]
            or not re.fullmatch(r"[0-9a-f]{32}", str(proof.get("invocation_id") or ""))
            or (expected["invocation_id"] is not None and proof.get("invocation_id") != expected["invocation_id"])
            or any(proof.get(key) != 0 for key in ("job_rows", "event_rows", "owned_leases"))
            or not isinstance(proof.get("commit_failure_at_us"), int)
            or not re.fullmatch(r"[0-9a-f]{64}", str(proof.get("manifest_sha256") or ""))
            or not isinstance(proof.get("operational_relative_path"), str)
            or not isinstance(proof.get("operational_device"), int)
            or not isinstance(proof.get("operational_inode"), int)):
        raise RecoveryError("sqlite-activation-remote-proof-invalid")
    return proof


def preview_fingerprint(payload: Mapping[str, Any]) -> str:
    stable = {
        "schema": payload["schema"],
        "release_run_id": payload["release_run_id"],
        "operation_id": payload["operation_id"],
        "source": payload["source"],
        "runner": payload["runner"],
        "target": payload["target"],
        "failure": payload["failure"],
        "recovery_case": payload.get("recovery_case"),
        "activation_failure_proof": payload.get("activation_failure_proof"),
        "predependency_previous_release": payload.get("predependency_previous_release"),
        "predependency_diff": payload.get("predependency_diff"),
        "selective_b9_diff": payload.get("selective_b9_diff"),
        "selective_previous_recovery": payload.get("selective_previous_recovery"),
        "prestate": payload["prestate"],
        "finance_acceptance": payload.get("finance_acceptance"),
        "existing_started_owner": payload.get("existing_started_owner"),
        "stages": payload["stages"],
        "forbidden_stages": payload["forbidden_stages"],
    }
    if payload.get('pr1483_preparation_continuation') is not None:
        stable['pr1483_preparation_continuation'] = payload['pr1483_preparation_continuation']
    if payload['release_run_id'] == PR1701_RUN:
        stable['secondary_baseline'] = payload['secondary_baseline']
    if payload['release_run_id'] == PR1692_RUN:
        stable['worker_readbacks'] = payload['worker_readbacks']
    if "activation_completion_proof" in payload:
        stable["activation_completion_proof"] = payload["activation_completion_proof"]
    return digest(canonical_bytes(stable))


def collect_completed_activation(command: list[str]) -> dict[str, Any]:
    result = _run_stage(command)
    if result.returncode != 0:
        raise RecoveryError("existing-activation-readback-failed")
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RecoveryError("existing-activation-readback-invalid") from exc
    if value != {"status": "skipped_maintenance", "reason": "skipped_maintenance"}:
        raise RecoveryError("existing-activation-not-skipped-maintenance")
    return value


def build_stage_commands(
    target: Any, merge: str, metadata_sha: str, expected_main_pid: int,
    *, case: RecoveryCase = RecoveryCase.STORAGE_TAIL, release_run_id: int = EXPECTED_ACTIVATION_RELEASE_RUN_ID
) -> dict[str, Any]:
    from apps import registry_upload_http_entrypoint_hosted_runtime as hosted

    root_storage = hosted._build_root_storage_policy_commands(target)["status_artifact_readback"]
    if not root_storage or not target.status_command:
        raise RecoveryError("recovery-tail-contract-incomplete")
    status = hosted._remote_shell_command(
        target, f"cd {shlex.quote(target.target_dir)} && {target.status_command}"
    )
    auth = hosted._build_auth_env_preflight_command(target)
    runtime_dir = str(target.runtime_env.get("REGISTRY_UPLOAD_RUNTIME_DIR") or "").strip()
    if str(target.runtime_env.get("CHANGE_REGISTRY_OBSERVER_ENABLED") or "").lower() not in {"1", "true", "yes", "on"}:
        raise RecoveryError("change-registry-activation-not-enabled")
    if not runtime_dir or not target.environment_file:
        raise RecoveryError("change-registry-contract-incomplete")
    unit = f"wb-core-change-registry-activation@{merge}.service"
    activation_readback_shell = (
        f"cd {shlex.quote(target.target_dir)} && python3 apps/change_registry_observer.py "
        f"--runtime-dir {shlex.quote(runtime_dir)} --env-file {shlex.quote(target.environment_file)} "
        f"activation-status --deployed-sha {shlex.quote(merge)}"
    )
    activation = hosted._remote_shell_command(
        target, f"set -eu; systemctl start {shlex.quote(unit)}; {activation_readback_shell}"
    )
    activation_readback = hosted._remote_shell_command(target, activation_readback_shell)
    completion_script = f"""
import hashlib, json, os, subprocess
from pathlib import Path
path=Path({str(target.target_dir.rstrip('/') + '/.wb-core-deploy.json')!r})
expected_sha={metadata_sha!r}; expected_commit={merge!r}; expected_pid={int(expected_main_pid)!r}
raw=path.read_bytes()
if hashlib.sha256(raw).hexdigest()!=expected_sha: raise SystemExit(31)
value=json.loads(raw)
if value.get('commit')!=expected_commit or value.get('deployment_complete') is not False: raise SystemExit(32)
runtime_sha=(path.parent/'.wb-core-runtime-sha').read_text(encoding='utf-8').strip()
pid=subprocess.run(['systemctl','show','--property','MainPID','--value',{target.service_name!r}],check=True,text=True,capture_output=True).stdout.strip()
if runtime_sha!=expected_commit or pid!=str(expected_pid): raise SystemExit(34)
before=dict(value); value['deployment_complete']=True
if value.get('deployed_at')!=before.get('deployed_at'): raise SystemExit(33)
new=(json.dumps(value,ensure_ascii=True,sort_keys=True,separators=(',',':'))+'\\n').encode()
temp=path.with_name(path.name+'.recovery.tmp')
with temp.open('wb') as handle:
    handle.write(new); handle.flush(); os.fsync(handle.fileno())
os.replace(temp,path)
directory_fd=os.open(str(path.parent),os.O_RDONLY)
try: os.fsync(directory_fd)
finally: os.close(directory_fd)
print(json.dumps({{'before_sha256':expected_sha,'after_sha256':hashlib.sha256(new).hexdigest(),'commit':expected_commit,'deployed_at':value.get('deployed_at')}},sort_keys=True))
"""
    completion = _remote_python_command(target)
    commands = {
        "root_storage_readback": root_storage,
        "status": status,
        "auth": auth,
        "activation": activation,
        "activation_readback": activation_readback,
        "completion": completion,
        "completion_input": completion_script,
    }
    if ((case is RecoveryCase.SQLITE_ACTIVATION or unchanged_dependency_tail_case(case)) or cleaner_completion_case(case, release_run_id) or backup_capacity_case(case, release_run_id) or storage_tail_precomplete_case(case, release_run_id)):
        expected_merge = STORAGE_TAIL_PRECOMPLETE_PROFILE["merge_sha"] if storage_tail_precomplete_case(case, release_run_id) else BACKUP_CAPACITY_MERGE_SHA if backup_capacity_case(case, release_run_id) else _sqlite_activation_profile(release_run_id)["merge_sha"] if case is RecoveryCase.SQLITE_ACTIVATION else cleaner_merge(release_run_id) if cleaner_completion_case(case, release_run_id) else _predependency_profile(release_run_id)["receipt"]["merge_sha"]
        if target.target_id != "wb_core_eu_hosted_runtime_active" or runtime_dir != "/opt/wb-core-runtime/state" or merge != expected_merge:
            raise RecoveryError("sqlite-activation-target-contract-invalid")
        commands["cleaner_precomplete_probe"] = hosted._remote_shell_command(
            target, f"cd {shlex.quote(target.target_dir)} && /usr/bin/python3 apps/search_cluster_cleaner_release_probe.py "
            f"--phase before_complete --expected-sha {shlex.quote(merge)} --runtime-dir {shlex.quote(runtime_dir)}"
        )
    if cleaner_completion_case(case, release_run_id):
        # The original log proves successful skipped activation. Never replay it.
        del commands["activation"]
    if case is RecoveryCase.BUYER_CHROME_RESERVE:
        policy_rel = "artifacts/registry_upload_http_entrypoint/root_storage_policy_v1.json"
        policy_blob = _git(["rev-parse", f"{merge}:{policy_rel}"]).stdout.strip()
        reserve_script = f"""import json,os,subprocess
from pathlib import Path
policy=Path({str(Path(target.target_dir) / policy_rel)!r})
actual=subprocess.run(['git','hash-object',str(policy)],check=True,text=True,capture_output=True).stdout.strip()
if actual!={policy_blob!r}: raise SystemExit(54)
threshold=int(json.loads(policy.read_text())['thresholds_bytes']['normal_available'])
fs=os.statvfs('/')
if threshold!=25*1024**3 or fs.f_bavail*fs.f_frsize<threshold: raise SystemExit(55)
print(json.dumps({{'normal_root_reserve_bytes':threshold,'root_device':os.stat('/').st_dev}}))
"""
        commands['buyer_root_reserve'] = hosted._remote_shell_command(target, 'python3 -c ' + shlex.quote(reserve_script))
    if unchanged_dependency_tail_case(case):
        commands["root_storage_status"] = hosted._build_root_storage_policy_commands(target)["status"]
        commands["npm_dependencies"] = hosted._build_autoanswers_node_dependencies_command(target)
    if normal_activation_tail_case(case):
        if target.service_name != "wb-core-registry-http.service" or target.restart_command != "systemctl restart wb-core-registry-http.service":
            raise RecoveryError("normal-tail-restart-contract-invalid")
        managed = hosted._build_managed_systemd_commands(target)
        storage = hosted._build_root_storage_policy_commands(target)
        nginx = hosted._build_nginx_public_routes_command(target, target_file=TARGET_FILE, dry_run=False)
        required = {"prepare": hosted._build_autoanswers_prepare_deploy_command(target), "install": managed["install"], "daemon_reload": managed["daemon_reload"], "nginx": nginx, "restart": hosted._remote_shell_command(target, f"cd {shlex.quote(target.target_dir)} && {target.restart_command}"), "reconcile": managed["reconcile"], "barrier": managed["preflight"], "storage": storage["status"], "storage_readback": storage["status_artifact_readback"], "status": status, "auth": auth}
        if any(value is None for value in required.values()):
            raise RecoveryError("normal-tail-builder-contract-incomplete")
        commands["normal_activation_tail"] = required
    return commands


def _run_stage(command: list[str], *, input_text: str | None = None, timeout: int = 90) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        input=input_text,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _must_succeed(name: str, command: list[str], *, input_text: str | None = None) -> dict[str, Any]:
    timeout = 720 if name == "autoanswers-prepare-deploy" else 180 if name in {"systemd-reconcile", "managed-service-status"} else 90
    result = _run_stage(command, input_text=input_text, timeout=timeout)
    if result.returncode != 0:
        raise RecoveryError(f"{name}-failed-{result.returncode}")
    return {"stage": name, "stdout_sha256": digest(result.stdout.encode())}


def _bounded_status_readback(command: list[str], *, sleep: Any = time.sleep) -> dict[str, Any]:
    # Exact hosted status-readback budget: 37 attempts × 5 seconds. Only this
    # read is retried; SSH transport ambiguity never triggers another mutation.
    attempts, retry_seconds = 37, 5.0
    for attempt in range(1, attempts + 1):
        result = _run_stage(command, timeout=180)
        if result.returncode == 0:
            return {"stage": "managed-service-status", "stdout_sha256": digest(result.stdout.encode()), "attempt": attempt}
        if result.returncode == 255:
            raise RecoveryError("managed-service-status-transport-ambiguous")
        if attempt < attempts:
            sleep(retry_seconds)
        else:
            raise RecoveryError(f"managed-service-status-failed-{result.returncode}")
    raise AssertionError("unreachable")

def _publish_once(client: release.GitHub, pr: int, marker: str, payload: Mapping[str, Any], *,
                  require_new: bool = False) -> None:
    existing = _matching_comments(client, pr, marker)
    if existing:
        if require_new:
            raise RecoveryError("recovery-marker-already-present")
        if len(existing) == 1 and canonical_bytes(existing[0]) == canonical_bytes(payload):
            return
        raise RecoveryError("recovery-marker-conflict")
    body = marker + "\n```json\n" + json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n```"
    try:
        client.post(f"/issues/{pr}/comments", {"body": body})
    except Exception as exc:
        if require_new:
            raise RecoveryError("recovery-comment-ambiguous") from exc
        readback = _matching_comments(client, pr, marker)
        if len(readback) != 1 or canonical_bytes(readback[0]) != canonical_bytes(payload):
            raise RecoveryError("recovery-comment-ambiguous")
    readback = _matching_comments(client, pr, marker)
    if len(readback) != 1 or canonical_bytes(readback[0]) != canonical_bytes(payload):
        raise RecoveryError("recovery-comment-readback-invalid")


EXPECTED_SELECTIVE_PREVIOUS_RECOVERY_RUN_ID = 35779223543


def _selective_previous_recovery_proof(client: release.GitHub) -> dict[str, Any]:
    run = client.get(f"/actions/runs/{EXPECTED_SELECTIVE_PREVIOUS_RECOVERY_RUN_ID}")
    if (run.get("name"), run.get("path"), run.get("event"), run.get("status"), run.get("conclusion")) != (
        "Post-merge Release Recovery", ".github/workflows/release-recovery.yml", "workflow_dispatch", "completed", "success"
    ):
        raise RecoveryError("selective-previous-recovery-run-invalid")
    artifacts = client.get(f"/actions/runs/{EXPECTED_SELECTIVE_PREVIOUS_RECOVERY_RUN_ID}/artifacts?per_page=100")
    candidates = [item for item in (artifacts.get("artifacts") or []) if str(item.get("name") or "").startswith("release-recovery-") and item.get("expired") is not True]
    if len(candidates) != 1:
        raise RecoveryError("selective-previous-recovery-artifact-invalid")
    raw = client.request("GET", f"/actions/artifacts/{int(candidates[0]['id'])}/zip", raw=True)
    receipt = _json_file(_zip_files(raw, "selective-previous-recovery-artifact"), "recovery-receipt.json", "selective-previous-recovery-receipt")
    if receipt.get("schema") != RECOVERY_SCHEMA or receipt.get("state") != "complete" or receipt.get("source", {}).get("merge_sha") != EXPECTED_SELECTIVE_PREVIOUS_DEPLOYED_SHA:
        raise RecoveryError("selective-previous-recovery-receipt-invalid")
    return {"run_id": EXPECTED_SELECTIVE_PREVIOUS_RECOVERY_RUN_ID, "artifact_id": int(candidates[0]["id"]),
            "receipt_sha256": digest(canonical_bytes(receipt)), "source_merge_sha": EXPECTED_SELECTIVE_PREVIOUS_DEPLOYED_SHA}


def _predependency_previous_release_proof(client: release.GitHub, release_run_id=PREDEPENDENCY_RELEASE_RUN_ID) -> dict[str, Any]:
    profile = _predependency_profile(release_run_id)
    previous_run = profile["previous_run_id"]
    previous = profile["previous_receipt"]
    if not isinstance(previous, Mapping) or not isinstance(previous_run, int):
        raise RecoveryError("predependency-previous-release-not-reviewed")
    run = client.get(f"/actions/runs/{previous_run}")
    if (run.get("name"), run.get("path"), run.get("event"), run.get("run_attempt"), run.get("status"), run.get("conclusion"), run.get("head_sha")) != (
        RELEASE_WORKFLOW, RELEASE_WORKFLOW_PATH, profile["previous_event"], 1, "completed", "success", profile["previous_run_head"]
    ):
        raise RecoveryError("predependency-previous-release-run-invalid")
    artifacts = client.get(f"/actions/runs/{previous_run}/artifacts?per_page=100")
    expected_name = f"release-receipt-{previous['gate_run_id']}"
    candidates = [item for item in artifacts.get("artifacts", []) if item.get("name") == expected_name and item.get("expired") is not True]
    if len(candidates) != 1:
        raise RecoveryError("predependency-previous-release-artifact-invalid")
    raw = client.request("GET", f"/actions/artifacts/{int(candidates[0]['id'])}/zip", raw=True)
    receipt = _json_file(_zip_files(raw, "predependency-previous-release-artifact"), "release-receipt.json", "predependency-previous-release-receipt")
    if any(receipt.get(key) != value for key, value in previous.items()) or (
        receipt.get("schema"), receipt.get("state"), receipt.get("reason"), receipt.get("release_kind")
    ) != (release.RECEIPT_SCHEMA, "done", None, "live_runtime"):
        raise RecoveryError("predependency-previous-release-receipt-invalid")
    return {"run_id": previous_run, "artifact_id": int(candidates[0]["id"]),
            "receipt_sha256": digest(canonical_bytes(receipt)), "previous_deployed_sha": receipt["deployed_sha"]}


# This exception accepts honest degraded diagnostics, never fabricates healthy
# status or edits the runtime artifact. It expires with the existing backup RPO.
BACKUP_CAPACITY_RELEASE_RUN_ID = 41294599188
BACKUP_CAPACITY_MERGE_SHA = "bfe4706ece716b93c26327f3bab268671ca9e3e7"
BACKUP_CAPACITY_OWNER = "release-v3-4283bce676c40e4a73a9adc7833e3d56"
BACKUP_CAPACITY_FAILURE = {
    "at": "2026-10-31T16:02:06.231173Z",
    "error": "FinanceStorageBackupRotationError: canonical split exceeds the hard per-set byte cap",
    "plan_fingerprint": "",
}
BACKUP_CAPACITY_IDENTITIES = {
    "policy": "sha256:7b7b5fbb54251995bd63e4f075ba50339c29b579f46ed72f5cf4fff2e75efddc",
    "selector": "sha256:801f469f944f8a53344f4e6f232196f782b500c3d908041b3f9b72b8bb70bc74",
    "intent": "sha256:3c67cbb089bf44c978341e039ef110768c14bddbfff90ecd8a2d6ca1c5a197d3",
}


def backup_capacity_case(case: RecoveryCase, release_run_id: int) -> bool:
    return case is RecoveryCase.STORAGE_TAIL and release_run_id == BACKUP_CAPACITY_RELEASE_RUN_ID


def validate_backup_capacity_proof(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Accept only the immutable pre-copy cap failure with live physical room."""
    def require(ok: bool, reason: str) -> None:
        if not ok:
            raise RecoveryError("backup-capacity-" + reason)

    for name, expected in BACKUP_CAPACITY_IDENTITIES.items():
        item = payload.get(name) or {}
        require(item.get("fingerprint") == expected, "identity-drift")
        unsigned = {key: value for key, value in item.items() if key != "fingerprint"}
        require("sha256:" + digest(canonical_bytes(unsigned)) == expected, "identity-drift")
    health = dict(payload.get("health") or {})
    storage = dict(payload.get("storage") or {})
    registry = dict(storage.get("storage_registry") or {})
    roles = dict(registry.get("roles") or {})
    require(health.get("last_failure") == BACKUP_CAPACITY_FAILURE, "failure-not-exact")
    require(health.get("status") == "degraded" and health.get("blockers") == ["last scheduled backup attempt failed"], "health-blockers")
    require(health.get("next_replacement_capacity") is True, "insufficient-reserve")
    require(health.get("retained_backup_id") == "finance-backup-8d7d8182cf84e0178e34" and health.get("retained_count") == 1, "retained-drift")
    require(isinstance(health.get("age_seconds"), (int, float)) and 0 <= health["age_seconds"] < 604800 and health.get("rpo_seconds") == 604800, "rpo-expired")
    require(storage.get("status") == "normal" and storage.get("safe_for_discretionary_root_writes") is True, "root-health")
    require(not storage.get("unregistered_large_root_files") and not registry.get("current_root_producer_violations") and not registry.get("unregistered_destination_violations"), "storage-violations")
    require(set(roles) == {"root", "backup", "generation", "warehouse_backup"}, "role-inventory")
    for name, role in roles.items():
        require(role.get("identity_ok") is True and role.get("identity_error_fields") == [], "filesystem-identity")
        if name != "backup":
            require(role.get("reserve_breached") is False and int(role.get("required_reserve_bytes", -1)) >= 0 and int(role.get("available_bytes", -1)) >= int(role["required_reserve_bytes"]), "other-reserve")
    backup = roles["backup"]
    require(backup.get("reserve_mode") == "finance_next_replacement_plus_emergency" and backup.get("required_reserve_bytes") == -1 and backup.get("reserve_breached") is True, "backup-diagnostic")
    alert = {"code": "storage_reserve_breach", "severity": "critical", "role": "backup", "available_bytes": backup["available_bytes"], "required_reserve_bytes": -1,
             "reserve_error": "Finance backup reserve evidence is not healthy: status=degraded, blockers=['last scheduled backup attempt failed']"}
    require(storage.get("alerts") == [alert] and registry.get("alerts") == [alert] and registry.get("ok") is False, "other-alerts")
    require(payload.get("emergency_reserve_bytes") == 4 * 1024**3, "emergency-reserve")
    require(re.fullmatch(r"sha256:[0-9a-f]{64}", str(health.get("canonical_source_manifest_sha256") or "")) is not None, "source-manifest")
    source = int(health.get("canonical_source_bytes") or 0)
    required = int(health.get("next_replacement_required_bytes") or 0)
    require(source > 0 and required == source + 8 * 1024**3 + 64 * 1024**2 + 1024**2, "capacity-basis")
    available = min(int(health.get("available_bytes", -1)), int(backup["available_bytes"]))
    reserve = required + 4 * 1024**3
    require(available >= reserve, "insufficient-reserve")
    require(payload.get("pending_transactions") == [], "pending-transaction")
    return {"acceptance": "exact-historical-cap-failure-with-live-capacity", "health_status": "degraded",
            "required_reserve_bytes": reserve, "available_bytes": available, "margin_bytes": available - reserve,
            "identities": dict(BACKUP_CAPACITY_IDENTITIES),
            "source_manifest_sha256": health.get("canonical_source_manifest_sha256"),
            "root_policy_sha256": storage.get("policy_sha256")}


def collect_backup_capacity_proof(target: Any, source: Mapping[str, Any], release_run_id: int) -> dict[str, Any]:
    if (release_run_id != BACKUP_CAPACITY_RELEASE_RUN_ID or source.get("pull_request") != 1527
            or source.get("merge_sha") != BACKUP_CAPACITY_MERGE_SHA
            or source.get("original_operation_id") != BACKUP_CAPACITY_OWNER
            or target.target_id != "wb_core_eu_hosted_runtime_active"
            or target.target_dir != "/opt/wb-core-runtime/app"):
        raise RecoveryError("backup-capacity-release-not-exact")
    policy_path = ROOT / target.root_storage_policy_file
    expected_policy_sha256 = digest(policy_path.read_bytes())
    # Two bounded native health reads bracket the full storage scan. Neither
    # writes artifacts, takes writer leases, repairs state, nor hashes DB bytes.
    script = f'''
import hashlib, json, sys
from pathlib import Path
sys.path.insert(0, {target.target_dir!r})
from packages.application.root_storage_policy import load_policy, collect_root_storage_status
from packages.application.finance_storage_backup_rotation import backup_rotation_health
from packages.application.finance_backup_admission import _read_intent
runtime = Path('/opt/wb-core-runtime/state')
backup = runtime / 'backups/finance-storage-split-snapshots'
remote_policy = Path({str(Path(target.target_dir) / target.root_storage_policy_file)!r})
assert hashlib.sha256(remote_policy.read_bytes()).hexdigest() == {expected_policy_sha256!r}, 'root policy drift'
policy = load_policy(remote_policy)
assert Path('/opt/wb-core-runtime/app/.wb-core-runtime-sha').read_text().strip() == {BACKUP_CAPACITY_MERGE_SHA!r}
health_before = backup_rotation_health(runtime)
storage = collect_root_storage_status(policy=policy)
health = backup_rotation_health(runtime)
assert health_before.get('canonical_source_manifest_sha256') == health.get('canonical_source_manifest_sha256'), 'source drift'
transactions = backup / 'transactions'
pending = [p.name for p in transactions.iterdir() if p.is_symlink() or not p.is_file() or json.loads(p.read_text()).get('phase') != 'completed'] if transactions.exists() else []
result = dict(health=health, storage=storage, policy=json.loads((backup/'retention_policy.json').read_text()), selector=json.loads((backup/'current.json').read_text()), intent=_read_intent(runtime), pending_transactions=pending, emergency_reserve_bytes=policy['storage_registry']['filesystems']['backup']['emergency_reserve_bytes'])
print(json.dumps(result, sort_keys=True))
'''
    return validate_backup_capacity_proof(_run_remote_json(target, script))


def recheck_backup_capacity_proof(target: Any, preview: Mapping[str, Any]) -> dict[str, Any]:
    proof = collect_backup_capacity_proof(target, preview['source'], int(preview['release_run_id']))
    previous = preview.get('backup_capacity_proof') or {}
    for key in ('identities', 'source_manifest_sha256', 'root_policy_sha256'):
        if proof.get(key) != previous.get(key):
            raise RecoveryError('backup-capacity-proof-drift')
    return {"stage": "exact-historical-backup-capacity-readback", "proof": proof}


def build_preview(client: release.GitHub, release_run_id: int, target: Any) -> dict[str, Any]:
    if profile := installed_completion(release_run_id):
        return profile.run(client, target, 'preview')
    if release_run_id == PR1692_RUN:
        from ci.pr1692_completion import terminal_readback
        return terminal_readback(client, target, publish=False)
    evidence = collect_evidence(client, release_run_id)
    original = evidence["original_receipt"]
    case = RecoveryCase(str(evidence["recovery_case"]))
    runner = prove_repo_only_descendant(client, original)
    prestate = collect_prestate(target, original["merge_sha"], require_incomplete=True, case=case)
    activation_failure_proof = (collect_sqlite_activation_failure(target, evidence["failure"], release_run_id)
                                if case is RecoveryCase.SQLITE_ACTIVATION else None)
    operation = recovery_operation_id(release_run_id, original)
    result = {
        "schema": RECOVERY_SCHEMA,
        "mode": "preview",
        "state": "reviewable",
        "release_run_id": release_run_id,
        "operation_id": operation,
        "source": {
            "pull_request": original["pull_request"],
            "gate_run_id": original["gate_run_id"],
            "base_sha": original["base_sha"],
            "head_sha": original["head_sha"],
            "merge_sha": original["merge_sha"],
            "original_operation_id": original["operation_id"],
            "original_receipt_sha256": evidence["original_receipt_sha256"],
            "gate_plan_sha256": evidence["gate_plan"]["plan_sha256"],
        },
        "runner": runner,
        "target": {"target_id": target.target_id, "ssh_destination": target.ssh_destination, "target_dir": target.target_dir},
        "failure": evidence["failure"],
        "recovery_case": case.value,
        "activation_failure_proof": activation_failure_proof,
        "predependency_previous_release": _predependency_previous_release_proof(client, release_run_id) if unchanged_dependency_tail_case(case) else None,
        "predependency_diff": _predependency_diff_proof(release_run_id) if unchanged_dependency_tail_case(case) else None,
        "selective_b9_diff": _selective_b9_diff_proof() if case is RecoveryCase.SELECTIVE_B9_ACTIVATION else None,
        "selective_previous_recovery": _selective_previous_recovery_proof(client) if case is RecoveryCase.SELECTIVE_B9_ACTIVATION else None,
        "prestate": prestate,
        "finance_acceptance": prestate["finance_pilot"]["write_mode"],
        "stages": (["root-storage-status-artifact-readback", "managed-service-status", "auth-preflight", "change-registry-activation-exact-target", "cleaner-before-complete-probe", "deployment-metadata-cas-complete", "final-runtime-services-health-finance-pilot-readback"] if case is RecoveryCase.SQLITE_ACTIVATION else ["root-storage-status-artifact-readback", "managed-service-status", "auth-preflight", "change-registry-activation-exact-target", "deployment-metadata-cas-complete", "final-runtime-services-health-finance-pilot-readback"] if not normal_activation_tail_case(case) else ["auth-preflight", "root-storage-status", "systemd-barrier-preflight", "autoanswers-prepare-deploy", "systemd-install", "daemon-reload", "nginx", "registry-http-restart", "systemd-reconcile", "root-storage-readback", "managed-service-status", "auth-readback", "change-registry-activation-exact-target", "deployment-metadata-cas-complete", "final-runtime-services-health-finance-pilot-readback"]),
        "forbidden_stages": (["merge", "rsync", "dependencies", "systemd-install", "restart", "nginx"] if not normal_activation_tail_case(case) else ["merge", "rsync", "chown", "dependency-install"]),
    }
    if unchanged_dependency_tail_case(case):
        result["stages"].insert(0, "root-storage-status-refresh")
        if not prestate["predependency_live_contract"]["dependency_versions"]["npm_modules"]["installed"]:
            result["stages"].insert(result["stages"].index("autoanswers-prepare-deploy"), "locked-npm-dependencies-once-and-readback")
        result["forbidden_stages"] = ["merge", "rsync", "chown", "os-pip-browser-dependency-install"]
        result["stages"].insert(result["stages"].index("deployment-metadata-cas-complete"), "cleaner-before-complete-probe")
    result['existing_started_owner'] = (
        collect_existing_started_owner(target, result['source'])
        if case in {RecoveryCase.STORAGE_TAIL, RecoveryCase.BUYER_CHROME_RESERVE} else None
    )
    if case is RecoveryCase.BUYER_CHROME_RESERVE and result["existing_started_owner"] is None:
        raise RecoveryError("buyer-chrome-started-owner-required")
    if cleaner_completion_case(case, release_run_id):
        if result["existing_started_owner"] is None:
            raise RecoveryError("cleaner-completion-started-owner-required")
        if nested := nested_cleaner_evidence(release_run_id):
            nested.verify_before(target, prestate, result["existing_started_owner"])
        commands = build_stage_commands(target, original["merge_sha"], prestate["metadata_sha256"],
                                        int(prestate["main_pid"]), case=case, release_run_id=release_run_id)
        result["activation_completion_proof"] = collect_completed_activation(commands["activation_readback"])
        _must_succeed("cleaner-before-complete-preview", commands["cleaner_precomplete_probe"])
        i = result["stages"].index("change-registry-activation-exact-target")
        result["stages"][i:i + 1] = ["existing-activation-readback", "cleaner-before-complete-probe"]
        result["forbidden_stages"].append("change-registry-activation")
    if backup_capacity_case(case, release_run_id):
        if result['existing_started_owner'] is None:
            raise RecoveryError('backup-capacity-started-owner-required')
        result['backup_capacity_proof'] = collect_backup_capacity_proof(target, result['source'], release_run_id)
        result['stages'][0] = 'exact-historical-backup-capacity-readback'
        result['stages'].insert(result['stages'].index('deployment-metadata-cas-complete'), 'cleaner-before-complete-probe')
    if storage_tail_precomplete_case(case, release_run_id):
        result['stages'].insert(result['stages'].index('deployment-metadata-cas-complete'), 'cleaner-before-complete-probe')
    if release_run_id == PR1701_RUN:
        from ci import pr1701_secondary_recovery as workers
        workers.plan(target, result)
    result["preview_fingerprint"] = preview_fingerprint(result)
    return result


def _receipt_marker(operation: str) -> str:
    return f"<!-- {RECEIPT_MARKER} operation={operation} -->"


def _phase_marker(operation: str, phase: str) -> str:
    return f"<!-- wb-core-release-recovery-phase operation={operation} phase={phase} -->"


def _claim_marker(operation: str) -> str:
    return f"<!-- {CLAIM_MARKER} operation={operation} -->"


def _deploy_protection_identity(target, source):
    return dict(app_dir=target.target_dir,
        runtime_dir=target.runtime_env['REGISTRY_UPLOAD_RUNTIME_DIR'],
        env_file=target.environment_file,
        operation=source.get('original_operation_id') or source['operation_id'],
        expected_sha=source['merge_sha'])


def _claim_deploy_protection(target, source):
    from apps import registry_upload_http_entrypoint_hosted_runtime as hosted
    from packages.application.business_data_deploy_protection import remote_shell
    identity = _deploy_protection_identity(target, source)
    return [_must_succeed('deploy-owner-' + action,
        hosted._remote_shell_command(target, remote_shell(action, **identity)))
        for action in ('claim', 'recovery-start')]


def _resume_started_deploy_protection(target, source):
    from apps import registry_upload_http_entrypoint_hosted_runtime as hosted
    from packages.application.business_data_deploy_protection import remote_shell
    identity = _deploy_protection_identity(target, source)
    return [_must_succeed('deploy-owner-' + action,
        hosted._remote_shell_command(target, remote_shell(action, **identity)))
        for action in ('check', 'recovery-start')]


def _protect_deploy_command(target, source, command):
    from packages.application.business_data_deploy_protection import guarded_shell
    return [*command[:-1], guarded_shell(command[-1], **_deploy_protection_identity(target, source))]


def _finish_deploy_protection(target, source):
    """Fresh owner phase + exact final markers; no restart/source/CAS replay."""
    from apps import registry_upload_http_entrypoint_hosted_runtime as hosted
    from packages.application.business_data_deploy_protection import remote_shell
    identity = _deploy_protection_identity(target, source)
    return _must_succeed('deploy-owner-final-readback',
                        hosted._remote_shell_command(target, remote_shell('finish', **identity)))


def _finish_recovery_owner(target, source, release_run_id, final):
    if release_run_id == PR1701_RUN:
        from ci import pr1701_secondary_recovery as workers
        workers.final_readback(target)
    nested = nested_cleaner_evidence(release_run_id)
    if nested is None:
        return _finish_deploy_protection(target, source)
    nested.verify_finance(final['finance_pilot'])
    nested.verify_owner(target)
    result = _finish_deploy_protection(target, source)
    nested.verify_owner(target, complete=True)
    return result


def existing_recovery_readback(
    client: release.GitHub,
    release_run_id: int,
    expected_fingerprint: str,
    target: Any,
) -> dict[str, Any] | None:
    """Resolve a prior claim without constructing a new incomplete preview."""

    if profile := installed_completion(release_run_id):
        operation = recovery_operation_id(release_run_id, profile.SOURCE)
        if (_matching_comments(client, profile.PR, _claim_marker(operation))
                or _matching_comments(client, profile.PR, _receipt_marker(operation))
                or (profile.PR in {1779, 1804} and _matching_comments(client, profile.PR, _phase_marker(operation, 'native-owner-finish')))):
            return profile.run(client, target, 'readback' if profile.PR in {1779, 1804} else 'apply', expected_fingerprint)
        return None

    if release_run_id == PR1692_RUN:
        from ci.pr1692_completion import terminal_readback
        return terminal_readback(client, target, publish=True, fingerprint=expected_fingerprint)
    evidence = collect_evidence(client, release_run_id)
    original = evidence["original_receipt"]
    case = RecoveryCase(str(evidence["recovery_case"]))
    runner = prove_repo_only_descendant(client, original)
    operation = recovery_operation_id(release_run_id, original)
    pr = int(original["pull_request"])
    receipts = _matching_comments(client, pr, _receipt_marker(operation))
    claims = _matching_comments(client, pr, _claim_marker(operation))
    if receipts:
        if len(receipts) != 1 or receipts[0].get("state") != "complete":
            raise RecoveryError("recovery-receipt-invalid")
        receipt = receipts[0]
        if (
            receipt.get("operation_id") != operation
            or receipt.get("source", {}).get("merge_sha") != original["merge_sha"]
            or receipt.get("preview_fingerprint") != expected_fingerprint
            or len(claims) != 1
        ):
            raise RecoveryError("recovery-receipt-binding-invalid")
        final = collect_prestate(target, original["merge_sha"], require_incomplete=False, case=case)
        try:
            owner = _finish_recovery_owner(target, original, release_run_id, final)
        except RecoveryError:
            return {**receipt, 'state': 'ambiguous', 'reason': 'deploy-owner-final-readback-unproven',
                    'fresh_final_readback': final, 'runner_readback': runner}
        return {**receipt, "fresh_final_readback": final, "runner_readback": runner,
                'deploy_owner_readback': owner}
    if not claims:
        return None
    if len(claims) != 1:
        raise RecoveryError("recovery-claim-count-invalid")
    claim = claims[0]
    if (
        claim.get("state") != "claimed"
        or claim.get("operation_id") != operation
        or claim.get("source", {}).get("merge_sha") != original["merge_sha"]
        or claim.get("preview_fingerprint") != expected_fingerprint
    ):
        raise RecoveryError("recovery-claim-binding-invalid")
    try:
        final = collect_prestate(target, original["merge_sha"], require_incomplete=False, case=case)
    except RecoveryError:
        if normal_activation_tail_case(case):
            phases = _matching_comments(client, pr, f"<!-- wb-core-release-recovery-phase operation={operation}")
            reason = (
                "selective-claim-incomplete-readback-only"
                if case is RecoveryCase.SELECTIVE_B9_ACTIVATION
                else "normal-claim-incomplete-readback-only"
            )
            return {"schema": RECOVERY_SCHEMA, "state": "blocked", "operation_id": operation,
                    "source": claim["source"], "preview_fingerprint": claim.get("preview_fingerprint"),
                    "reason": reason, "phase_evidence": phases,
                    "runner_readback": runner}
        return {
            "schema": RECOVERY_SCHEMA,
            "state": "ambiguous",
            "operation_id": operation,
            "source": claim["source"],
            "preview_fingerprint": claim.get("preview_fingerprint"),
            "reason": "existing-claim-without-complete-readback",
            "runner_readback": runner,
        }
    try:
        owner = _finish_recovery_owner(target, original, release_run_id, final)
    except RecoveryError:
        return {'schema': RECOVERY_SCHEMA, 'state': 'ambiguous', 'operation_id': operation,
                'source': claim['source'], 'preview_fingerprint': expected_fingerprint,
                'reason': 'deploy-owner-final-readback-unproven', 'final_readback': final,
                'runner_readback': runner}
    completed = {
        "schema": RECOVERY_SCHEMA,
        "state": "complete",
        "operation_id": operation,
        "source": claim["source"],
        "preview_fingerprint": claim.get("preview_fingerprint"),
        "final_readback": final,
        "finance_acceptance": final["finance_pilot"]["write_mode"],
        "recovered_from_existing_claim": True,
        'deploy_owner_readback': owner,
    }
    _publish_once(client, pr, _receipt_marker(operation), completed)
    return completed


def apply_recovery(
    client: release.GitHub,
    preview: Mapping[str, Any],
    expected_fingerprint: str,
    target: Any,
) -> dict[str, Any]:
    if profile := installed_completion(preview.get('release_run_id')):
        if profile.PR in {1779, 1804} and preview.get('mode') in {'existing-claim-readback-preview', 'existing-complete-readback-preview'}:
            return profile.run(client, target, 'readback', expected_fingerprint)
        return profile.run(client, target, 'apply', expected_fingerprint)
    if preview.get("release_run_id") == PR1692_RUN:
        from ci.pr1692_completion import terminal_readback
        return terminal_readback(client, target, publish=True, fingerprint=expected_fingerprint)
    if preview.get("preview_fingerprint") != expected_fingerprint:
        raise RecoveryError("preview-fingerprint-mismatch")
    operation = str(preview["operation_id"])
    pr = int(preview["source"]["pull_request"])
    receipt_marker = _receipt_marker(operation)
    claim_marker = _claim_marker(operation)
    case = RecoveryCase(str(preview.get("recovery_case") or RecoveryCase.STORAGE_TAIL.value))
    release_run_id = int(preview["release_run_id"])
    if _matching_comments(client, pr, receipt_marker) or _matching_comments(client, pr, claim_marker):
        raise RecoveryError("recovery-identity-already-claimed")

    commands = build_stage_commands(
        target, preview["source"]["merge_sha"], preview["prestate"]["metadata_sha256"], int(preview["prestate"]["main_pid"]), case=case, release_run_id=int(preview["release_run_id"])
    )
    def protected(command):
        return _protect_deploy_command(target, preview['source'], command)
    def buyer_reserve():
        if case is RecoveryCase.BUYER_CHROME_RESERVE:
            return [_must_succeed('buyer-chrome-normal-root-reserve', commands['buyer_root_reserve'])]
        return []
    # Read-only capacity proof precedes even recovery-start of the held owner.
    initial_reserve = buyer_reserve()
    # These stages precede the durable runtime mutation claim. The exact
    # predependency case refreshes only the derived storage status artifact. A
    # stale artifact or failed service/auth check must not consume the identity.
    # Every supported mutating tail owns the original deploy, including the
    # status artifact, activation and stdin completion CAS. A missing old helper
    # refuses recovery-start before any of those mutations.
    started_owner = preview.get('existing_started_owner')
    if (cleaner_completion_case(case, release_run_id) or case is RecoveryCase.BUYER_CHROME_RESERVE) and started_owner is None:
        raise RecoveryError("cleaner-completion-started-owner-required")
    if started_owner is not None:
        if case not in {RecoveryCase.STORAGE_TAIL, RecoveryCase.BUYER_CHROME_RESERVE}:
            raise RecoveryError('existing-started-owner-case-invalid')
        current_owner = collect_existing_started_owner(target, preview['source'])
        if canonical_bytes(current_owner) != canonical_bytes(started_owner):
            raise RecoveryError('existing-started-owner-drift-before-stages')
        stages = _resume_started_deploy_protection(target, preview['source'])
    else:
        stages = _claim_deploy_protection(target, preview['source'])
    stages = initial_reserve + stages
    if unchanged_dependency_tail_case(case):
        stages.extend(buyer_reserve())
        stages.append(_must_succeed("root-storage-status-refresh", protected(commands["root_storage_status"])))
    if backup_capacity_case(case, release_run_id):
        if started_owner is None:
            raise RecoveryError('backup-capacity-started-owner-required')
        stages.append(recheck_backup_capacity_proof(target, preview))
    else:
        stages.append(_must_succeed("root-storage-readback", commands["root_storage_readback"]))
    if release_run_id != PR1701_RUN:
        stages.extend([
            _must_succeed("status", commands["status"]),
            _must_succeed("auth", commands["auth"]),
        ])

    if unchanged_dependency_tail_case(case):
        stages.append(_must_succeed("systemd-barrier-preflight", commands["normal_activation_tail"]["barrier"]))

    claim = {
        "schema": RECOVERY_SCHEMA,
        "state": "claimed",
        "operation_id": operation,
        "source": preview["source"],
        "preview_fingerprint": expected_fingerprint,
        "target": preview["target"],
    }
    _publish_once(client, pr, claim_marker, claim)

    try:
        # Repeat every target and source guard after the durable claim and
        # immediately before the first production mutation.  A changed PID,
        # metadata hash, or main ref invalidates the reviewed preview.
        fresh = collect_prestate(
            target, preview["source"]["merge_sha"], require_incomplete=True, case=case
        )
        if canonical_bytes(fresh) != canonical_bytes(preview["prestate"]):
            raise RecoveryError("target-prestate-drift-after-claim")
        fresh_runner = prove_repo_only_descendant(client, preview["source"])
        if canonical_bytes(fresh_runner) != canonical_bytes(preview["runner"]):
            raise RecoveryError("trusted-main-drift-after-claim")
        if started_owner is not None and canonical_bytes(
            collect_existing_started_owner(target, preview['source'])
        ) != canonical_bytes(started_owner):
            raise RecoveryError('existing-started-owner-drift-after-claim')
        if release_run_id == PR1701_RUN:
            from ci import pr1701_secondary_recovery as workers
            stages.extend(workers.update_workers(target, preview, commands))
        if backup_capacity_case(case, release_run_id):
            stages.append(recheck_backup_capacity_proof(target, preview))
        if preview.get('pr1483_preparation_continuation') is not None:
            from ci.pr1483_preparation_continuation import clear_stopped_sync_health
            stages.append(clear_stopped_sync_health(client, target, preview))
        if case is RecoveryCase.SQLITE_ACTIVATION:
            current_proof = collect_sqlite_activation_failure(target, preview["failure"], int(preview["release_run_id"]))
            if canonical_bytes(current_proof) != canonical_bytes(preview.get("activation_failure_proof")):
                raise RecoveryError("sqlite-activation-failure-proof-drift-after-claim")
        if normal_activation_tail_case(case):
            if unchanged_dependency_tail_case(case) and canonical_bytes(_predependency_diff_proof(int(preview["release_run_id"]))) != canonical_bytes(preview["predependency_diff"]):
                raise RecoveryError("predependency-dependency-proof-drift-after-claim")
            if case is RecoveryCase.SELECTIVE_B9_ACTIVATION and canonical_bytes(
                _selective_b9_diff_proof()
            ) != canonical_bytes(preview["selective_b9_diff"]):
                raise RecoveryError("normal-tail-diff-drift-after-claim")
            if unchanged_dependency_tail_case(case) and not fresh["predependency_live_contract"]["dependency_versions"]["npm_modules"]["installed"]:
                phase = "00-locked-npm-dependencies"
                _publish_once(client, pr, _phase_marker(operation, "before-" + phase), {"schema": RECOVERY_SCHEMA, "state": "before", "operation_id": operation, "phase": phase, "preview_fingerprint": expected_fingerprint})
                stages.extend(buyer_reserve())
                stages.append(_must_succeed("locked-npm-dependencies", protected(commands["npm_dependencies"])))
                installed = collect_prestate(target, preview["source"]["merge_sha"], require_incomplete=True, case=case)
                # The only admitted state change is the previously absent locked
                # Node closure. A crash/SSH ambiguity consumes the identity; no
                # installer is resubmitted on readback of that claim.
                before = json.loads(json.dumps(fresh))
                after = json.loads(json.dumps(installed))
                modules = after["predependency_live_contract"]["dependency_versions"].pop("npm_modules")
                before["predependency_live_contract"]["dependency_versions"].pop("npm_modules")
                if modules != {"installed": True, "versions": "8.17.1 3.0.1"} or canonical_bytes(before) != canonical_bytes(after):
                    raise RecoveryError("predependency-npm-readback-or-target-drift")
                _publish_once(client, pr, _phase_marker(operation, "after-" + phase), {"schema": RECOVERY_SCHEMA, "state": "after", "operation_id": operation, "phase": phase, "preview_fingerprint": expected_fingerprint})
                fresh = installed
            tail = commands["normal_activation_tail"]
            phases = (("auth-preflight", tail["auth"]), ("root-storage-status", tail["storage"]), ("systemd-barrier-preflight", tail["barrier"]), ("autoanswers-prepare-deploy", tail["prepare"]), ("systemd-install", tail["install"]), ("daemon-reload", tail["daemon_reload"]), ("nginx", tail["nginx"]), ("registry-http-restart", tail["restart"]), ("systemd-reconcile", tail["reconcile"]), ("root-storage-status", tail["storage"]), ("root-storage-readback", tail["storage_readback"]), ("managed-service-status", tail["status"]), ("auth-readback", tail["auth"]))
            for ordinal, (phase, command) in enumerate(phases, start=1):
                phase_id = f"{ordinal:02d}-{phase}"
                marker = _phase_marker(operation, "before-" + phase_id)
                if _matching_comments(client, pr, marker):
                    raise RecoveryError("normal-tail-phase-already-recorded")
                _publish_once(client, pr, marker, {"schema": RECOVERY_SCHEMA, "state": "before", "operation_id": operation, "phase": phase_id, "preview_fingerprint": expected_fingerprint})
                stages.extend(buyer_reserve())
                command = protected(command)
                stages.append(_bounded_status_readback(command) if phase == "managed-service-status" else _must_succeed(phase, command))
                _publish_once(client, pr, _phase_marker(operation, "after-" + phase_id), {"schema": RECOVERY_SCHEMA, "state": "after", "operation_id": operation, "phase": phase_id, "preview_fingerprint": expected_fingerprint})
            restarted = collect_prestate(target, preview["source"]["merge_sha"], require_incomplete=True, case=case)
            unchanged = json.loads(json.dumps(fresh)); after = json.loads(json.dumps(restarted))
            if unchanged_dependency_tail_case(case):
                for path, transition in _predependency_profile(release_run_id)["unit_transitions"].items():
                    unit = Path(path).name
                    before_blobs = unchanged["predependency_live_contract"]["installed_unit_blob_hashes"]
                    after_blobs = after["predependency_live_contract"]["installed_unit_blob_hashes"]
                    if (before_blobs.get(unit) not in {transition["before"], transition["after"]}
                            or after_blobs.get(unit) != transition["after"]):
                        raise RecoveryError("normal-tail-unit-transition-not-exact")
                    # Only the reviewed installed unit advances during canonical
                    # install/reload. All other readback fields still compare.
                    before_blobs[unit] = transition["after"]
            for key in ("main_pid", "pilot_pid"):
                unchanged.pop(key, None); after.pop(key, None)
            if canonical_bytes(unchanged) != canonical_bytes(after) or int(restarted.get("main_pid") or 0) <= 0 or int(restarted["main_pid"]) == int(fresh["main_pid"]):
                raise RecoveryError("normal-tail-post-restart-drift")
            fresh = restarted
            commands = build_stage_commands(target, preview["source"]["merge_sha"], fresh["metadata_sha256"], int(fresh["main_pid"]), case=case, release_run_id=int(preview["release_run_id"]))
        if cleaner_completion_case(case, release_run_id):
            proof = collect_completed_activation(commands["activation_readback"])
            if proof != preview.get("activation_completion_proof"):
                raise RecoveryError("existing-activation-proof-drift")
            stages.append({"stage": "existing-activation-readback", "stdout_sha256": digest(canonical_bytes(proof))})
        else:
            stages.extend(buyer_reserve())
            activation = _run_stage(protected(commands["activation"]))
            if activation.returncode != 0:
                readback = _run_stage(commands["activation_readback"])
                if readback.returncode != 0:
                    raise RecoveryError(f"activation-ambiguous-{activation.returncode}")
                stages.append({"stage": "activation-readback", "stdout_sha256": digest(readback.stdout.encode())})
            else:
                stages.append({"stage": "activation", "stdout_sha256": digest(activation.stdout.encode())})
        if ((case is RecoveryCase.SQLITE_ACTIVATION or unchanged_dependency_tail_case(case)) or cleaner_completion_case(case, release_run_id) or backup_capacity_case(case, release_run_id) or storage_tail_precomplete_case(case, release_run_id)):
            stages.extend(buyer_reserve())
            stages.append(_must_succeed("cleaner-before-complete-probe", protected(commands["cleaner_precomplete_probe"])))
        if release_run_id == PR1701_RUN:
            workers.verify_held(collect_existing_started_owner(target, preview['source']))
            workers.live_proof(target, pristine=False)
            stages.extend(workers.verify_phase(target, 'before_complete'))
        before_completion = collect_prestate(
            target, preview["source"]["merge_sha"], require_incomplete=True, case=case
        )
        if canonical_bytes(before_completion) != canonical_bytes(fresh):
            raise RecoveryError("target-drift-before-completion")
        if nested := nested_cleaner_evidence(release_run_id):
            current_owner = collect_existing_started_owner(target, preview['source'])
            if current_owner != started_owner:
                raise RecoveryError('existing-started-owner-drift-before-completion')
            nested.verify_before(target, before_completion, current_owner)
        completion_runner = prove_repo_only_descendant(client, preview["source"])
        if canonical_bytes(completion_runner) != canonical_bytes(fresh_runner):
            raise RecoveryError("trusted-main-drift-before-completion")
        if backup_capacity_case(case, release_run_id):
            stages.append(recheck_backup_capacity_proof(target, preview))
        stages.extend(buyer_reserve())
        completion = _run_stage(protected(commands["completion"]), input_text=commands["completion_input"])
        if completion.returncode != 0:
            # Never repeat the CAS write.  Accept only an exact complete target
            # readback, otherwise leave the durable claim unresolved.
            final = collect_prestate(target, preview["source"]["merge_sha"], require_incomplete=False, case=case)
            stages.append({"stage": "completion-readback", "stdout_sha256": digest(canonical_bytes(final))})
        else:
            stages.append({"stage": "completion", "stdout_sha256": digest(completion.stdout.encode())})
        final = collect_prestate(target, preview["source"]["merge_sha"], require_incomplete=False, case=case)
        stages.append(_finish_recovery_owner(target, preview['source'], release_run_id, final))
    except Exception as exc:
        reason = exc.reason if isinstance(exc, RecoveryError) else type(exc).__name__
        return {
            "schema": RECOVERY_SCHEMA,
            "state": "ambiguous",
            "operation_id": operation,
            "source": preview["source"],
            "preview_fingerprint": expected_fingerprint,
            "reason": reason,
            "completed_stages": stages,
        }

    completed = {
        "schema": RECOVERY_SCHEMA,
        "state": "complete",
        "operation_id": operation,
        "source": preview["source"],
        "preview_fingerprint": expected_fingerprint,
        "completed_stages": stages,
        "final_readback": final,
        "finance_acceptance": final["finance_pilot"]["write_mode"],
        "recovered_from_existing_claim": False,
    }
    _publish_once(client, pr, receipt_marker, completed)
    return completed


def write_output(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical_bytes(payload) + b"\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("preview", "apply"))
    parser.add_argument("--repository", default=REPOSITORY)
    parser.add_argument("--release-run-id", required=True, type=int)
    parser.add_argument("--preview-fingerprint", default="")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        raise SystemExit("GITHUB_TOKEN is required")
    if args.command == "apply" and not re.fullmatch(r"[0-9a-f]{64}", args.preview_fingerprint):
        raise SystemExit("--preview-fingerprint is required for apply")
    client = release.GitHub(args.repository, token)
    from apps import registry_upload_http_entrypoint_hosted_runtime as hosted

    target = hosted.load_hosted_runtime_target(TARGET_FILE)
    with tempfile.TemporaryDirectory(prefix="wb-core-release-recovery-") as directory:
        release.configure_ssh(Path(directory))
        if args.release_run_id == 39568090548:
            from ci.pr1483_preparation_continuation import run
            result = run(client, target, args.command, args.preview_fingerprint)
        elif args.release_run_id in {45470334066, 45514713724, 45797154129, 46407514675, 46611740739, 46873618315, 47056466695, 47289240476, 53211290872}:
            from ci.pr1623_presync_recovery import run
            result = run(client, target, args.command, args.preview_fingerprint, release_run_id=args.release_run_id)
        elif args.release_run_id == 45473903471:
            from ci.pr1623_dependency_continuation import run
            result = run(client, target, args.command, args.preview_fingerprint)
        elif args.command == "preview":
            result = build_preview(client, args.release_run_id, target)
        else:
            existing = existing_recovery_readback(
                client, args.release_run_id, args.preview_fingerprint, target
            )
            if existing is not None:
                result = existing
            else:
                preview = build_preview(client, args.release_run_id, target)
                result = apply_recovery(
                    client, preview, args.preview_fingerprint, target
                )
    write_output(args.output, result)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result.get("state") in {"reviewable", "complete"} else 2
