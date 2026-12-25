import json
import runpy
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "export_openapi.py"


def test_render_is_deterministic_json() -> None:
    module = runpy.run_path(str(SCRIPT))
    first = module["render"]()
    assert first == module["render"]()
    spec = json.loads(first)
    assert spec["info"]["title"] == "Wealth Intelligence API"
    assert "/api/v1/health" in spec["paths"]
