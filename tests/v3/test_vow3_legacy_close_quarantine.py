from datetime import UTC, datetime

from app.v3.close_rejection_guard import CloseRejectionGuard
from app.v3.persistence import InventoryEvent


def test_vow3_actual_legacy_http_400_evidence_is_quarantined_on_upgrade():
    event = InventoryEvent(
        event_id="vow3:20261207:close-error",
        inventory_id="VOW3.DE:legacy",
        event_type="CLOSE_SUBMISSION_FAILED",
        occurred_at=datetime(2026, 12, 7, 8, 3, 2, tzinfo=UTC),
        payload={
            "action_id": "vow3:20261207",
            "position_id": "3653920403", "symbol": "VOW3.DE",
            "requested_units": 3.94087848, "pre_close_units": 4.691522,
            "full_close": False,
            "error_type": "ClosePositionRejectedError",
            "error": (
                "eToro explicitly rejected close submission: "
                "position_id=3653920403, status=400"
            ),
        }, strategy_version="INVENTORY_RR5_ETORO5_V1",
    )
    hold = CloseRejectionGuard((event,)).blocked["3653920403"]
    assert hold.http_status == 400
    assert hold.requested_units == 3.94087848
    assert not hold.full_close
