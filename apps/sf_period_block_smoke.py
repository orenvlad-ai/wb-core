"""Минимальный smoke-check для artifact-backed sf_period adapter."""

from dataclasses import asdict
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from packages.adapters.sf_period_block import ArtifactBackedSfPeriodSource
from packages.application.sf_period_block import SfPeriodBlock, transform_legacy_payload
from packages.contracts.sf_period_block import SfPeriodRequest


ARTIFACTS = ROOT / "artifacts" / "sf_period_block"


def main() -> None:
    source = ArtifactBackedSfPeriodSource(ARTIFACTS)
    block = SfPeriodBlock(source)
    result = asdict(
        block.execute(
            SfPeriodRequest(
                snapshot_type="sf_period",
                snapshot_date="2026-04-05",
                nm_ids=[210183919, 210184534],
            )
        )
    )
    if result["result"]["kind"] != "success":
        raise SystemExit(f"unexpected result kind: {result['result']['kind']}")
    if result["result"]["count"] != 2:
        raise SystemExit(f"unexpected result count: {result['result']['count']}")
    for selected in ({"localizationPercent": 100}, {}, {"localizationPercent": ["bad"]}):
        product = {"nmId": 210183142, "feedbackRating": 4.9}
        payload = {"snapshot_date": "2026-12-14", "data": {"products": [
            {"product": product, "statistic": {"selected": selected}},
        ]}}
        item = transform_legacy_payload(payload).result.items[0]
        assert asdict(item) == {"nm_id": 210183142, "feedback_rating": 4.9}
        del product["feedbackRating"]
        try:
            transform_legacy_payload(payload)
        except ValueError as error:
            assert "feedbackRating" in str(error)
        else:
            raise AssertionError("missing feedbackRating must remain visible")
    print("normal: ok")
    print("smoke-check passed")


if __name__ == "__main__":
    main()
