"""Derive exact worker assignments from the base-owned plan and its check map."""
from __future__ import annotations

from select_checks import PlanError, canonical_bytes, digest

PARALLEL_MIN_COMMANDS = 25


def layout(plan, mapping):
    commands = plan["commands"]
    positions = {}
    for i, command in enumerate(commands):
        if (not isinstance(command, list) or not command
                or not all(isinstance(arg, str) and arg for arg in command)
                or command[0] not in {"python3", "node"} or tuple(command) in positions):
            raise PlanError(f"invalid or repeated command at index {i}")
        positions[tuple(command)] = i

    # Use the same trusted script matching contract as select_checks.
    prerequisites = {}
    for i, command in enumerate(commands):
        if len(command) < 2 or command[0] != "python3":
            continue
        for spec in mapping.get("command_dependencies", {}).values():
            if command[1] in spec["scripts"]:
                for setup in spec.get("commands", []):
                    index = positions.get(tuple(setup))
                    if index is None or index >= i:
                        raise PlanError(f"prerequisite missing or out of order for command {i}")
                    prerequisites.setdefault(i, set()).add(index)

    indices = list(range(len(commands)))
    roles = {"checks": indices, "core": []}
    if len(indices) >= PARALLEL_MIN_COMMANDS:
        setup_indices = {item for required in prerequisites.values() for item in required}
        main_work = [i for i in indices if i not in setup_indices]
        for offset, role in enumerate(roles):
            assigned = set(main_work[offset::2])
            # A prerequisite can itself have prerequisites. Positions always decrease.
            for i in reversed(indices):
                if i in assigned:
                    assigned.update(prerequisites.get(i, ()))
            roles[role] = sorted(assigned)
    return roles, prerequisites


def proof(plan, role, indices):
    return digest(canonical_bytes([plan["plan_sha256"], role, indices]))
