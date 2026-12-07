def test_viewer_is_the_local_operator_and_hides_secrets(client):
    response = client.get("/api/me")
    assert response.status_code == 200
    body = response.json()
    assert body["simulated"] is False
    assert body["name"] == "Local operator"
    assert "token" not in body
    assert "sub" not in body
    assert "email" not in body
    assert "claims" not in body
    assert client.post("/api/auth/login").status_code == 404


def test_forged_identity_header_is_rejected(client):
    response = client.get("/api/me", headers={"x-cursor-identity-v2": "not-a-token"})
    assert response.status_code == 401


def test_sample_corpus_filters_export_and_dorks(client):
    seeded = client.post("/api/demo/seed")
    assert seeded.status_code == 200
    job = seeded.json()
    assert job["sample"] is True
    assert job["tweets_captured"] > 10
    job_id = job["id"]

    narrowed = client.get(f"/api/jobs/{job_id}/results", params={"q": "sandbag", "min_likes": 20})
    assert narrowed.status_code == 200
    payload = narrowed.json()
    assert payload["total"] >= 1
    assert all("sandbag" in tweet["text"].lower() for tweet in payload["tweets"])

    exported = client.get(f"/api/jobs/{job_id}/export", params={"format": "handles", "q": "gauge"})
    assert exported.status_code == 200
    assert "sablegauge" in exported.text
    assert "attachment;" in exported.headers["content-disposition"]

    missing = client.get("/api/jobs/does-not-exist/results")
    assert missing.status_code == 404

    blocked = client.post("/api/jobs", json={"keywords_all": "river", "date_start": "2019-03-01", "date_end": "2019-03-08"})
    assert blocked.status_code == 409

    preview = client.post(
        "/api/query/preview",
        json={"keywords_all": "levee", "date_start": "2019-03-01", "date_end": "2019-03-14", "chunk_size": "weekly"},
    )
    assert preview.status_code == 200
    body = preview.json()
    assert "levee" in body["query"]
    assert len(body["chunks"]) == 2

    pdf = client.get(f"/api/jobs/{job_id}/export", params={"format": "pdf", "q": "sandbag"})
    assert pdf.status_code == 200
    assert pdf.content.startswith(b"%PDF")
    assert b"sandbag" in pdf.content.lower() or b"Sandbag" in pdf.content

    missing_name = client.post(f"/api/jobs/{job_id}/records", json={"last": " "})
    assert missing_name.status_code == 400

    dorks = client.get(f"/api/jobs/{job_id}/dorks", params={"q": "sandbag"})
    assert dorks.status_code == 200
    assert dorks.json()["links"]
    assert all(link["url"].startswith("https://") for link in dorks.json()["links"])


def test_x_bearer_comes_from_the_env_and_stays_off_the_response(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATA_DB", str(tmp_path / "s.db"))
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    token = "x" * 48
    monkeypatch.setenv("STRATA_X_BEARER", token)
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as client:
        status = client.get("/api/auth/status")
        assert status.status_code == 200
        body = status.json()
        assert body["signed_in"] is True
        assert body["configured"] is True
        assert token not in status.text
        assert "bearer" not in status.text.lower()


def test_sweep_requires_handles_and_model_names_are_tight(client):
    seeded = client.post("/api/demo/seed")
    job_id = seeded.json()["id"]
    empty = client.post(f"/api/jobs/{job_id}/pivot/wayback", json={"handles": " "})
    assert empty.status_code == 400
    bad_model = client.post(
        f"/api/jobs/{job_id}/llm-filter",
        json={"prompt": "score the flood", "model": "../etc", "tweet_ids": ["9001001"], "lexical_fallback": True},
    )
    assert bad_model.status_code == 400
    huge = client.post("/api/query/preview", content=b'{"keywords_all":"' + b"a" * 80_000 + b'"}')
    assert huge.status_code == 413
