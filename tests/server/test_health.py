import pytest
from fastapi.testclient import TestClient

from swairm_server.app import create_app


def test_health_reports_ok() -> None:
    client = TestClient(create_app())

    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_api_docs_are_not_exposed() -> None:
    client = TestClient(create_app())

    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


def test_server_refuses_to_start_without_a_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SWAIRM_DATABASE_URL", raising=False)

    with pytest.raises(RuntimeError, match="SWAIRM_DATABASE_URL"), TestClient(create_app()):
        pass
