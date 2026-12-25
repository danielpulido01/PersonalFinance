from fastapi.testclient import TestClient

from app import __version__


def test_health_ok(client: TestClient) -> None:
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": __version__}


def test_health_is_non_sensitive(client: TestClient) -> None:
    body = client.get("/api/v1/health").text.lower()
    for word in ("postgres", "password", "database", "secret", "wi:wi"):
        assert word not in body


def test_api_responses_are_no_store_and_carry_request_id(client: TestClient) -> None:
    response = client.get("/api/v1/health")
    assert response.headers["cache-control"] == "no-store"
    assert len(response.headers["x-request-id"]) >= 8


def test_safe_incoming_request_id_is_propagated(client: TestClient) -> None:
    response = client.get("/api/v1/health", headers={"X-Request-ID": "abc12345-req"})
    assert response.headers["x-request-id"] == "abc12345-req"


def test_unsafe_incoming_request_id_is_replaced(client: TestClient) -> None:
    response = client.get("/api/v1/health", headers={"X-Request-ID": "bad id<script>"})
    assert response.headers["x-request-id"] != "bad id<script>"
    assert "<" not in response.headers["x-request-id"]


def test_openapi_served_under_api_v1(client: TestClient) -> None:
    spec = client.get("/api/v1/openapi.json").json()
    assert "/api/v1/health" in spec["paths"]
    assert "ErrorResponse" in spec["components"]["schemas"]
