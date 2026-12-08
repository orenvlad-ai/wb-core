"""Run the optional command coverage audit with python3 ci/audit_procedure_journal_cli.py."""

from pathlib import Path
import re
import sys


APPS = Path(__file__).resolve().parents[1] / "apps"
HISTORY_MARKERS = {
    "web_vitrina_history_group_repair": "with history_procedure_admission(args)",
    "web_vitrina_owned_history_worker": "with child_scope(",
}


def main():
    missing = []
    for path in sorted(APPS.glob("*.py")):
        if re.search(r"smoke|_test\.py$|^test_|fixture|bench", path.name):
            continue
        source = path.read_text()
        if not re.search(r"""if __name__\s*==\s*['"]__main__['"]""", source):
            continue
        marker = HISTORY_MARKERS.get(path.stem, "with cli_scope(")
        if marker == "with cli_scope(" and "main = guard_cli(" in source:
            marker = "from packages.application.business_data_procedure_admission import guard_cli"
        if marker not in source:
            missing.append(path.name)
    for name in missing:
        print(name)
    return int(bool(missing))


if __name__ == "__main__":
    sys.exit(main())
