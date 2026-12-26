"""The backup/restore drill's API snapshot comparison (scripts/drill_snapshot.py, WI-24)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "drill_snapshot.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("drill_snapshot", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["drill_snapshot"] = module
    spec.loader.exec_module(module)
    return module


drill = _load()


def test_normalize_drops_volatile_keys_recursively() -> None:
    body = {"request_id": "r1", "items": [{"id": "a", "generated_at": "t", "value": "1.00"}]}
    assert drill.normalize(body) == {"items": [{"id": "a", "value": "1.00"}]}


def test_differences_detect_changed_and_one_sided_labels() -> None:
    a = {"x": {"status": 200, "body": [1]}, "y": {"status": 200, "body": {}}}
    b = {"x": {"status": 200, "body": [2]}, "z": {"status": 200, "body": {}}}
    assert drill.differences(a, a) == []
    assert drill.differences(a, b) == ["x", "y", "z"]


def test_compare_cli(tmp_path: Path, capsys: object) -> None:
    same = {"accounts": {"status": 200, "body": []}}
    (tmp_path / "a.json").write_text(json.dumps(same), encoding="utf-8")
    (tmp_path / "b.json").write_text(json.dumps(same), encoding="utf-8")
    (tmp_path / "c.json").write_text(json.dumps({}), encoding="utf-8")
    assert drill.main(["--compare", str(tmp_path / "a.json"), str(tmp_path / "b.json")]) == 0
    assert drill.main(["--compare", str(tmp_path / "a.json"), str(tmp_path / "c.json")]) == 1


def test_endpoints_are_read_only_api_paths() -> None:
    for _label, path in drill.ENDPOINTS:
        assert path.startswith("/api/v1/")


def test_verify_blobs_decrypts_stored_blobs(tmp_path: Path) -> None:
    from app.core.config import Settings
    from app.core.storage import open_blob_store, write_key_file

    key = tmp_path / "secrets" / "blob.key"
    write_key_file(key)
    blob_dir = tmp_path / "blobs"
    store = open_blob_store(Settings(blob_dir=blob_dir, blob_key_file=key))
    store.put(b"synthetic statement bytes")
    assert drill.verify_blobs(blob_dir, key) == {"decrypted": 1, "failed": 0}
    other = tmp_path / "secrets" / "other.key"
    write_key_file(other)
    assert drill.verify_blobs(blob_dir, other) == {"decrypted": 0, "failed": 1}
