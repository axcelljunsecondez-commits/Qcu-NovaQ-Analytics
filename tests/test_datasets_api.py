"""Datasets API coverage: upload, retrieval, deletion, isolation, size limits."""

from __future__ import annotations

import io

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.api.main import create_app
from backend.api.settings import Settings
from backend.db.models import Dataset, Job, Scenario
from tests.helpers import clear_cookies, create_user, csrf_header, login
from tests.test_b10_dataset_purpose import upload as upload_analysis_dataset

CSV_GOOD = b"time,lambda,mu,c\n08:00-09:00,30,12,3\n09:00-10:00,45,12,4\n"
CSV_INJECTION = b"time,lambda,mu,c\n=HYPERLINK(\"http://x\"),30,12,3\n09:00-10:00,45,12,4\n"
CSV_MISSING_COLUMN = b"time,lambda\n08:00-09:00,30\n"
CSV_INVALID_NUMERIC = b"time,lambda,mu,c\n08:00-09:00,abc,12,3\n"


def make_xlsx_bytes() -> bytes:
    buffer = io.BytesIO()
    pd.DataFrame(
        {"time": ["08:00-09:00"], "lambda": [30.0], "mu": [12.0], "c": [3]}
    ).to_excel(buffer, index=False)
    return buffer.getvalue()


@pytest.fixture
def small_limit_app(db_engine, monkeypatch):
    monkeypatch.setenv("MAX_UPLOAD_BYTES", "1024")
    return create_app(engine=db_engine, settings=Settings())


@pytest.fixture
def small_limit_client(small_limit_app):
    return TestClient(small_limit_app)


def upload(client: TestClient, filename: str, data: bytes, headers: dict | None = None):
    return client.post(
        "/datasets",
        headers=headers,
        files={"file": (filename, data, "application/octet-stream")},
    )


def test_upload_csv_succeeds(db_engine, client):
    create_user(db_engine, "u@example.com", "pw")
    login(client, "u@example.com", "pw")
    response = upload(client, "segments.csv", CSV_GOOD, csrf_header(client))
    assert response.status_code == 201
    dataset = response.json()["dataset"]
    assert dataset["row_count"] == 2
    assert dataset["source_format"] == "csv"
    assert dataset["validation"]["ok"] is True


def test_upload_xlsx_succeeds(db_engine, client):
    create_user(db_engine, "u@example.com", "pw")
    login(client, "u@example.com", "pw")
    response = upload(client, "segments.xlsx", make_xlsx_bytes(), csrf_header(client))
    assert response.status_code == 201
    assert response.json()["dataset"]["source_format"] == "xlsx"


def test_upload_requires_auth(client):
    assert upload(client, "segments.csv", CSV_GOOD).status_code == 401


def test_upload_rejects_bad_extension(db_engine, client):
    create_user(db_engine, "u@example.com", "pw")
    login(client, "u@example.com", "pw")
    response = upload(client, "segments.txt", b"hello", csrf_header(client))
    assert response.status_code == 422


def test_upload_rejects_oversize(db_engine, small_limit_client, monkeypatch):
    create_user(db_engine, "u@example.com", "pw")
    login(small_limit_client, "u@example.com", "pw")
    big = b"x" * 2048
    response = upload(small_limit_client, "segments.csv", big, csrf_header(small_limit_client))
    assert response.status_code == 413


def test_upload_rejects_missing_columns(db_engine, client):
    create_user(db_engine, "u@example.com", "pw")
    login(client, "u@example.com", "pw")
    response = upload(client, "segments.csv", CSV_MISSING_COLUMN, csrf_header(client))
    assert response.status_code == 422


def test_upload_rejects_invalid_numeric(db_engine, client):
    create_user(db_engine, "u@example.com", "pw")
    login(client, "u@example.com", "pw")
    response = upload(client, "segments.csv", CSV_INVALID_NUMERIC, csrf_header(client))
    assert response.status_code == 422


def test_upload_sanitizes_formula_injection(db_engine, client):
    create_user(db_engine, "u@example.com", "pw")
    login(client, "u@example.com", "pw")
    response = upload(client, "segments.csv", CSV_INJECTION, csrf_header(client))
    assert response.status_code == 201
    dataset_id = response.json()["dataset"]["id"]
    detail = client.get(f"/datasets/{dataset_id}")
    stored = detail.json()["dataset"]["normalized"]
    assert stored[0]["time"] == "'=HYPERLINK(\"http://x\")"


def test_upload_sanitizes_filename(db_engine, client):
    create_user(db_engine, "u@example.com", "pw")
    login(client, "u@example.com", "pw")
    response = upload(client, "..\\..\\evil.csv", CSV_GOOD, csrf_header(client))
    assert response.status_code == 201
    assert response.json()["dataset"]["source_filename"] == "evil.csv"


def test_upload_sanitizes_filename_control_chars(db_engine, client):
    create_user(db_engine, "u@example.com", "pw")
    login(client, "u@example.com", "pw")
    response = upload(client, "..\\..\\evil\n\t\x00.csv", CSV_GOOD, csrf_header(client))
    assert response.status_code == 201
    assert response.json()["dataset"]["source_filename"] == "evil .csv"


def test_list_datasets_own_only(db_engine, client):
    create_user(db_engine, "alice@example.com", "pw")
    login(client, "alice@example.com", "pw")
    upload(client, "segments.csv", CSV_GOOD, csrf_header(client))

    clear_cookies(client)
    create_user(db_engine, "bob@example.com", "pw")
    login(client, "bob@example.com", "pw")
    listing = client.get("/datasets")
    assert listing.status_code == 200
    assert listing.json()["datasets"] == []


def test_get_dataset_returns_normalized_rows(db_engine, client):
    create_user(db_engine, "u@example.com", "pw")
    login(client, "u@example.com", "pw")
    dataset_id = upload(client, "segments.csv", CSV_GOOD, csrf_header(client)).json()["dataset"]["id"]
    detail = client.get(f"/datasets/{dataset_id}")
    assert detail.status_code == 200
    assert len(detail.json()["dataset"]["normalized"]) == 2


def test_cross_user_get_is_404(db_engine, client):
    create_user(db_engine, "alice@example.com", "pw")
    login(client, "alice@example.com", "pw")
    dataset_id = upload(client, "segments.csv", CSV_GOOD, csrf_header(client)).json()["dataset"]["id"]

    clear_cookies(client)
    create_user(db_engine, "bob@example.com", "pw")
    login(client, "bob@example.com", "pw")
    assert client.get(f"/datasets/{dataset_id}").status_code == 404


def test_get_missing_dataset_404(db_engine, client):
    create_user(db_engine, "u@example.com", "pw")
    login(client, "u@example.com", "pw")
    assert client.get("/datasets/99999").status_code == 404


def test_delete_dataset_own(db_engine, client):
    create_user(db_engine, "u@example.com", "pw")
    login(client, "u@example.com", "pw")
    dataset_id = upload(client, "segments.csv", CSV_GOOD, csrf_header(client)).json()["dataset"]["id"]
    response = client.delete(f"/datasets/{dataset_id}", headers=csrf_header(client))
    assert response.status_code == 200
    assert client.get(f"/datasets/{dataset_id}").status_code == 404


def test_delete_dataset_cascades_scenarios(db_engine, client, session_factory):
    create_user(db_engine, "u@example.com", "pw")
    login(client, "u@example.com", "pw")
    dataset_id = upload(client, "segments.csv", CSV_GOOD, csrf_header(client)).json()["dataset"]["id"]
    with session_factory() as db:
        db.add(
            Scenario(
                user_id=1,
                dataset_id=dataset_id,
                name="linked",
                settings_json={},
                results_json={},
            )
        )
        db.commit()
    client.delete(f"/datasets/{dataset_id}", headers=csrf_header(client))
    with session_factory() as db:
        remaining = db.execute(select(Scenario)).scalars().all()
    assert remaining == []


def test_cross_user_delete_is_404(db_engine, client):
    create_user(db_engine, "alice@example.com", "pw")
    login(client, "alice@example.com", "pw")
    dataset_id = upload(client, "segments.csv", CSV_GOOD, csrf_header(client)).json()["dataset"]["id"]
    clear_cookies(client)
    create_user(db_engine, "bob@example.com", "pw")
    login(client, "bob@example.com", "pw")
    response = client.delete(f"/datasets/{dataset_id}", headers=csrf_header(client))
    assert response.status_code == 404
    clear_cookies(client)
    login(client, "alice@example.com", "pw")
    assert client.get(f"/datasets/{dataset_id}").status_code == 200


def _delete_target(dataset: dict) -> dict:
    return {"id": dataset["id"], "generation": dataset["generation"]}


def _bulk_delete(client: TestClient, *datasets: dict):
    return client.post(
        "/datasets/bulk-delete",
        json={"datasets": [_delete_target(dataset) for dataset in datasets]},
        headers=csrf_header(client),
    )


def _review_upload(client: TestClient, analysis_id: int) -> dict:
    response = upload_analysis_dataset(client, analysis_id, "review")
    assert response.status_code == 201, response.text
    return response.json()["dataset"]


def test_bulk_delete_removes_review_uploads_and_keeps_planning_data(db_engine, client):
    create_user(db_engine, "owner@example.com", "pw")
    assert login(client, "owner@example.com", "pw") == 200
    planning = upload(client, "segments.csv", CSV_GOOD, csrf_header(client)).json()["dataset"]
    first = _review_upload(client, planning["analysis_id"])
    second = _review_upload(client, planning["analysis_id"])
    listed = {item["id"]: item for item in client.get("/datasets").json()["datasets"]}
    assert listed[planning["id"]]["can_delete"] is False
    assert listed[first["id"]]["can_delete"] is True
    assert listed[first["id"]]["generation"] == first["generation"]
    assert listed[second["id"]]["can_delete"] is True

    response = _bulk_delete(client, first, second)
    assert response.status_code == 200, response.text
    assert response.json()["deleted_ids"] == [first["id"], second["id"]]
    assert len({entry["receipt"] for entry in response.json()["receipts"]}) == 2
    assert client.get(f"/datasets/{first['id']}").status_code == 404
    assert client.get(f"/datasets/{second['id']}").status_code == 404
    assert client.get(f"/datasets/{planning['id']}").status_code == 200
    assert client.get(f"/analyses/{planning['analysis_id']}/current").json()["dataset"]["id"] == planning["id"]


@pytest.mark.parametrize("reference", ["older_planning", "scenario", "job_id", "job_generation"])
def test_bulk_delete_preserves_the_entire_batch_when_a_dataset_is_in_use(
    db_engine, client, session_factory, reference
):
    owner = create_user(db_engine, "owner@example.com", "pw")
    assert login(client, "owner@example.com", "pw") == 200
    first = upload(client, "segments.csv", CSV_GOOD, csrf_header(client)).json()["dataset"]
    analysis_id = first["analysis_id"]
    eligible = _review_upload(client, analysis_id)
    protected = first if reference == "older_planning" else _review_upload(client, analysis_id)
    if reference == "older_planning":
        newer = upload_analysis_dataset(client, analysis_id, "planning")
        assert newer.status_code == 201, newer.text
    if reference == "scenario":
        with session_factory() as db:
            db.add(Scenario(
                user_id=owner.id, analysis_id=analysis_id, dataset_id=protected["id"],
                name="Saved evidence", settings_json={}, results_json={},
            ))
            db.commit()
    elif reference.startswith("job_"):
        key = "dataset_id" if reference == "job_id" else "dataset_generation"
        value = protected["id"] if reference == "job_id" else protected["generation"]
        with session_factory() as db:
            db.add(Job(user_id=owner.id, kind="saved_evidence", params_json={key: value}))
            db.commit()

    listed = {item["id"]: item for item in client.get("/datasets").json()["datasets"]}
    assert listed[protected["id"]]["can_delete"] is False
    assert listed[eligible["id"]]["can_delete"] is True
    response = _bulk_delete(client, eligible, protected)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "dataset_in_use"
    assert client.get(f"/datasets/{eligible['id']}").status_code == 200
    assert client.get(f"/datasets/{protected['id']}").status_code == 200
    with session_factory() as db:
        if reference == "scenario":
            assert db.execute(select(Scenario.dataset_id)).scalar_one() == protected["id"]
        elif reference.startswith("job_"):
            assert db.execute(select(Job.params_json)).scalar_one() == {key: value}


def test_bulk_delete_rejects_stale_and_foreign_targets_without_mutation(db_engine, client, session_factory):
    owner = create_user(db_engine, "owner@example.com", "pw")
    other = create_user(db_engine, "other@example.com", "pw")
    assert login(client, "owner@example.com", "pw") == 200
    with session_factory() as db:
        own_dataset = Dataset(
            user_id=owner.id, name="Orphaned upload", source_filename="own.csv",
            source_format="csv", validation_report_json={},
        )
        foreign_dataset = Dataset(
            user_id=other.id, name="Other upload", source_filename="other.csv",
            source_format="csv", validation_report_json={},
        )
        db.add_all([own_dataset, foreign_dataset])
        db.commit()
        own = {"id": own_dataset.id, "generation": own_dataset.generation}
        foreign = {"id": foreign_dataset.id, "generation": foreign_dataset.generation}

    # A stale list selection can target a reused local SQLite integer ID, but never its new generation.
    stale = {**own, "generation": foreign["generation"]}
    assert _bulk_delete(client, own, stale | {"id": own["id"] + 1000}).status_code == 404
    assert _bulk_delete(client, stale).status_code == 404
    assert _bulk_delete(client, own, foreign).status_code == 404
    assert client.get(f"/datasets/{own['id']}").status_code == 200
    assert _bulk_delete(client, own).json()["deleted_ids"] == [own["id"]]
    with session_factory() as db:
        assert db.get(Dataset, foreign["id"]) is not None


def test_bulk_delete_requires_login_csrf_and_bounded_unique_valid_ids(db_engine, client):
    target = {"id": 1, "generation": "a" * 32}
    body = {"datasets": [target]}
    assert client.post("/datasets/bulk-delete", json=body).status_code == 401
    create_user(db_engine, "owner@example.com", "pw")
    assert login(client, "owner@example.com", "pw") == 200
    assert client.post("/datasets/bulk-delete", json=body).status_code == 403
    headers = csrf_header(client)
    invalid_batches = [
        [],
        [target, target],
        [{**target, "id": True}],
        [{**target, "id": 2_147_483_648}],
        [{**target, "generation": "not-a-generation"}],
        [{**target, "id": index} for index in range(1, 102)],
    ]
    for batch in invalid_batches:
        assert client.post("/datasets/bulk-delete", json={"datasets": batch}, headers=headers).status_code == 422


def test_upload_requires_csrf(db_engine, client):
    create_user(db_engine, "u@example.com", "pw")
    login(client, "u@example.com", "pw")
    assert upload(client, "segments.csv", CSV_GOOD).status_code == 403
