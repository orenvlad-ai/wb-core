"""Startup evidence for the two systemd-owned secondary workers."""

import json
import os
from pathlib import Path
import re

from packages.application.business_data_write_barrier import _atomic_write_private_json

CLEANER = 'wb-core-search-cluster-cleaner.service'
COMPLAINTS = 'wb-core-feedbacks-complaints-worker.service'
UNITS = (CLEANER, COMPLAINTS)
ROOT = Path(__file__).resolve().parents[2]


def startup_identity(app_dir=ROOT):
    invocation = os.environ.get('INVOCATION_ID', '')
    if not re.fullmatch('[0-9a-f]{32}', invocation):
        raise RuntimeError('invalid worker systemd invocation')
    sha = (app_dir / '.wb-core-runtime-sha').read_text().strip()
    metadata = json.loads((app_dir / '.wb-core-deploy.json').read_text())
    if not re.fullmatch('[0-9a-f]{40}', sha) or metadata.get('commit') != sha:
        raise RuntimeError('worker startup cannot bind the installed release')
    return dict(sha=sha, invocation=invocation, pid=os.getpid())


def publish_startup(runtime, unit, identity):
    if identity is not None:
        _atomic_write_private_json(Path(runtime) / ('.startup-' + unit + '.json'), identity)


def release_complete(identity, app_dir=ROOT):
    if identity is None:
        return True
    try:
        metadata = json.loads((app_dir / '.wb-core-deploy.json').read_text())
        return (metadata.get('commit') == identity['sha']
                and metadata.get('deployment_complete') is True
                and (app_dir / '.wb-core-runtime-sha').read_text().strip() == identity['sha'])
    except (OSError, ValueError):
        return False
