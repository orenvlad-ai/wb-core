#!/usr/bin/env python3
"""GROUP buyer freshness and exact frozen input survive public wire formats."""
from dataclasses import replace
from pathlib import Path
import json
import sys
from urllib.request import urlopen
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from apps.sheet_vitrina_v1_web_vitrina_browser_smoke import LocalWebVitrinaFixtureServer
from apps.web_vitrina_group_blocks_smoke import row
from packages.application.web_vitrina_group_blocks import include_group_rows
from packages.application.web_vitrina_window_read_context import window_read_context
from packages.application.web_vitrina_view_model import build_web_vitrina_view_model
from packages.application.web_vitrina_gravity_table_adapter import build_web_vitrina_gravity_table_adapter
from packages.application.web_vitrina_compact_table import compact_adapter_payload
from packages.application.web_vitrina_history_compiler import unpack_table
from packages.application.sheet_vitrina_v1_authenticated_buyer import extend_metrics_with_authenticated_buyer
from packages.contracts.registry_upload_bundle_v1 import ConfigV2Item


def main():
    day = '2026-04-20'
    fixture = LocalWebVitrinaFixtureServer(with_ready_snapshot=True)
    with fixture:
        runtime = fixture.entrypoint.runtime
        metrics = {m.metric_key: m for m in extend_metrics_with_authenticated_buyer([])}
        config = [ConfigV2Item(nm, True, str(nm), 'a', nm) for nm in (11, 12)]
        total = row('TOTAL', 'avg_effective_nonwallet_discount', values={day: .3})
        operands = []
        for nm, value, fresh in ((11, .2, True), (12, .4, False)):
            proof = {'source_key': 'wb_buyer_authenticated', 'business_date': day,
                'frozen_input_digest': 'frozen-published-input', 'slot_started_at': day + 'T12:00:00Z',
                'metric_observations': [{'measured_at': day + ('T12:05:00Z' if fresh else 'T09:00:00Z'),
                    'fresh_in_slot': fresh, 'observation_reference': f'run:{nm}'}],
                'current_slot_item_states': [{'nm_id': nm, 'state': 'observed' if fresh else 'pending',
                    'reason': '' if fresh else 'session_pause_tail', 'attempted_at': day + 'T12:05:00Z' if fresh else '',
                    'attempted_in_slot': fresh}], 'unvisited_nm_ids': [] if fresh else [nm]}
            operands.append(row('SKU', 'effective_nonwallet_discount', nm, {day: value},
                {day: {'source_provenance': proof, 'quality_state': 'exact'}}))
        with window_read_context(runtime.db_path, runtime_dir=runtime.runtime_dir):
            rows = include_group_rows([total, *operands], groups=[{'group_key': 'a', 'label': 'A'}],
                config=config, metrics=metrics, formulas={}, dates=[day], runtime=runtime, today=day,
                parameters3=lambda _: None, parameters4=lambda _: None)
        grouped = next(r for r in rows if r.scope_kind == 'GROUP')
        cell = grouped.presentation_by_date[day]
        assert abs(grouped.values_by_date[day] - .3) < 1e-10
        proof = cell['source_provenance']
        assert (proof['daily_covered_count'], proof['fresh_in_slot_count'], proof['requested_count']) == (2, 1, 2)
        assert proof['frozen_input_digest'] == 'frozen-published-input' and proof['slot_state'] == 'partial'
        assert proof['unvisited_nm_ids'] == [12] and '1/2' in cell['reason']
        contract = fixture.entrypoint.web_vitrina_block.build(page_route='/', read_route='/read',
            date_from=day, date_to=day)
        contract = replace(contract, rows=rows)
        wire = compact_adapter_payload(build_web_vitrina_gravity_table_adapter(build_web_vitrina_view_model(contract)))
        wire_group = next(r for r in wire['rows'] if r['row_id'] == grouped.row_id)
        assert wire_group['source_provenance_by_date'][day] == proof
        catalog, _ = unpack_table(wire)
        assert 'source_provenance_by_date' not in catalog['rows'][grouped.row_id]
        # The actual public local HTTP route must expose the same dated proof.
        with patch.object(fixture.entrypoint.web_vitrina_block, 'build', return_value=contract):
            with urlopen(fixture.base_url + '/v1/sheet-vitrina-v1/web-vitrina?date_from=' + day + '&date_to=' + day) as response:
                public = json.load(response)
        public_group = next(r for r in public['rows'] if r['row_id'] == grouped.row_id)
        assert public_group['presentation_by_date'][day]['source_provenance'] == proof
    print('wb_buyer_group_projection_smoke: OK')


if __name__ == '__main__':
    main()
