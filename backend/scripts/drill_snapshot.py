"""Read-only API snapshot for the backup/restore drill (scripts/backup_restore_drill.sh).

Logs in (no first-run setup: the stack must already hold the owner) and records the answers of
the main read endpoints, so the drill can prove that a restored instance serves the same
accounts, balances, reconciliation, reports, holdings and import history as the source.
Volatile values (request ids, server timestamps) are dropped by :func:`normalize`.

Usage (from ``backend/``)::

    WI_DEMO_PASSWORD=... python -m uv run python scripts/drill_snapshot.py \
        --api http://127.0.0.1:8000 --out snapshot.json
    python -m uv run python scripts/drill_snapshot.py --compare a.json b.json

Only synthetic demo data is ever snapshotted; the files stay in the drill's temp directory.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx2

V1 = "/api/v1"
# Keys whose values legitimately differ between two instances serving the same data.
VOLATILE_KEYS = frozenset(
    {"request_id", "generated_at", "computed_at", "server_time", "now", "expires_at"}
)

# (label, path) pairs of read-only endpoints over the synthetic Q1 2026 demo.
ENDPOINTS: tuple[tuple[str, str], ...] = (
    ("workspace", f"{V1}/workspace"),
    ("accounts", f"{V1}/accounts"),
    ("imports", f"{V1}/imports?limit=100"),
    ("transactions", f"{V1}/transactions?limit=200"),
    ("transfers", f"{V1}/transfers?limit=100"),
    ("net_worth_usd", f"{V1}/finance/net-worth?as_of=2026-03-31&currency=USD"),
    ("net_worth_crc", f"{V1}/finance/net-worth?as_of=2026-03-31&currency=CRC"),
    ("cash_flow_q1", f"{V1}/finance/cash-flow?start=2026-01-01&end=2026-03-31&currency=USD"),
    ("holdings_usd", f"{V1}/portfolio/holdings?as_of=2026-03-31&currency=USD"),
    ("fx_q1", f"{V1}/market-data/fx?pair=USD/CRC&start=2026-01-01&end=2026-03-31"),
)


def normalize(value: Any) -> Any:
    """Drop volatile keys recursively; everything else is compared exactly."""
    if isinstance(value, dict):
        return {k: normalize(v) for k, v in sorted(value.items()) if k not in VOLATILE_KEYS}
    if isinstance(value, list):
        return [normalize(v) for v in value]
    return value


def differences(a: dict[str, Any], b: dict[str, Any]) -> list[str]:
    """Labels whose normalized answers differ (or exist on one side only)."""
    return sorted(label for label in set(a) | set(b) if a.get(label) != b.get(label))


def snapshot(client: httpx2.Client) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for label, path in ENDPOINTS:
        response = client.get(path)
        out[label] = {"status": response.status_code, "body": normalize(response.json())}
    accounts = out["accounts"]["body"]
    items = accounts if isinstance(accounts, list) else accounts.get("items", [])
    for account in sorted(items, key=lambda a: str(a.get("id"))):
        response = client.get(f"{V1}/accounts/{account['id']}/reconciliation")
        out[f"reconciliation:{account.get('label')}"] = {
            "status": response.status_code,
            "body": normalize(response.json()),
        }
    return out


def verify_blobs(blob_dir: Path, key_file: Path) -> dict[str, int]:
    """Decrypt every stored blob with the blob key (AES-GCM authenticates each one)."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.core.config import Settings
    from app.core.storage import StorageError, open_blob_store

    store = open_blob_store(Settings(blob_dir=blob_dir, blob_key_file=key_file))
    ok = failed = 0
    for shard in sorted(p for p in blob_dir.iterdir() if p.is_dir()) if blob_dir.is_dir() else []:
        for path in sorted(shard.iterdir()):
            if not path.is_file() or path.name.startswith("."):
                continue
            try:
                store.get(path.name)
                ok += 1
            except StorageError:
                failed += 1
    return {"decrypted": ok, "failed": failed}


def _login(client: httpx2.Client, username: str, password: str) -> None:
    response = client.post(f"{V1}/auth/login", json={"username": username, "password": password})
    if response.status_code != 200:
        raise SystemExit(f"login failed: HTTP {response.status_code}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only API snapshot for the drill.")
    parser.add_argument("--api", default="http://127.0.0.1:8000")
    parser.add_argument("--username", default="demo")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--compare", nargs=2, type=Path, metavar=("A", "B"))
    parser.add_argument("--verify-blobs", nargs=2, type=Path, metavar=("BLOB_DIR", "KEY_FILE"))
    args = parser.parse_args(argv)
    if args.verify_blobs:
        result = verify_blobs(*args.verify_blobs)
        print(json.dumps(result))
        return 0 if result["failed"] == 0 and result["decrypted"] > 0 else 1
    if args.compare:
        a, b = (json.loads(p.read_text(encoding="utf-8")) for p in args.compare)
        diff = differences(a, b)
        print(json.dumps({"endpoints": len(a), "identical": not diff, "differences": diff}))
        return 0 if not diff else 1
    password = os.environ.get("WI_DEMO_PASSWORD")
    if not password or not args.out:
        print("Set WI_DEMO_PASSWORD and --out.", file=sys.stderr)
        return 2
    base = args.api.rstrip("/")
    with httpx2.Client(base_url=base, headers={"Origin": base}, timeout=60.0) as client:
        _login(client, args.username, password)
        data = snapshot(client)
    args.out.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    # Reconciliation may legitimately be unavailable for some account types; the drill compares
    # those statuses too, but only the fixed endpoints must answer 200.
    fixed = {label for label, _ in ENDPOINTS}
    failed = sorted(k for k, v in data.items() if k in fixed and v["status"] != 200)
    print(json.dumps({"endpoints": len(data), "non_200": failed}))
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
