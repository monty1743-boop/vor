import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATA_DB", str(tmp_path / "search.db"))
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    from app.main import app

    with TestClient(app) as test_client:
        yield test_client
