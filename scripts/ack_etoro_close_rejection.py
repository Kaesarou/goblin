"""Operator-only inspection/acknowledgment of an eToro DEMO CLOSE 4xx quarantine.

Requires the same deployment environment and broker-scoped data volume.
The runtime MUST be stopped: RuntimeStorageScope takes its exclusive lock.
Default: read-only dry-run (no CLOSE, no BUY, no DB update).
"""
from __future__ import annotations

import argparse
import json

from app.brokers.etoro.resilient_client import ResilientEtoroClient
from app.config.settings import Settings
from app.runtime.storage_scope import RuntimeStorageScope
from app.v3.close_rejection_guard import acknowledge_explicit_close_rejection
from app.v3.persistence import InventoryEventStore


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--position-id", required=True)
    parser.add_argument("--expected-units", type=float, required=True)
    parser.add_argument("--reason", required=True,
                        help="Human diagnosis and corrective action already completed")
    parser.add_argument("--apply", action="store_true",
                        help="Write an audited acknowledgment (default is dry run)")
    args = parser.parse_args(argv)
    settings = Settings()
    if settings.broker != "etoro_demo":
        raise RuntimeError("Only eToro DEMO can use this operator acknowledgment")
    with RuntimeStorageScope(settings):
        event_store = InventoryEventStore(settings.position_store_path)
        broker = ResilientEtoroClient(settings=settings)
        result = acknowledge_explicit_close_rejection(
            event_store=event_store, broker=broker,
            position_id=args.position_id,
            expected_broker_units=args.expected_units,
            reason=args.reason, apply=args.apply,
        )
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
