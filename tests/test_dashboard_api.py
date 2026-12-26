from __future__ import annotations

import io
import json

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
import pytest

import dashboard_api
import portal_api


class FakeS3:
    def __init__(self, manifest: dict[str, object] | None = None, failure: dict[str, str] | None = None) -> None:
        self.manifest = manifest
        self.failure = failure
        self.presigned: list[dict[str, object]] = []

    def generate_presigned_url(self, operation: str, **kwargs: object) -> str:
        self.presigned.append({"operation": operation, **kwargs})
        return f"https://example.test/{operation}/{len(self.presigned)}"

    def get_object(self, *, Key: str = "", **_kwargs: object) -> dict[str, object]:
        if Key.startswith("failed/") and self.failure:
            return {"Body": io.BytesIO(json.dumps(self.failure).encode("utf-8"))}
        if self.manifest is None:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(json.dumps(self.manifest).encode("utf-8"))}


def _event(*, body: dict[str, object] | None = None, key: str | None = None) -> dict[str, object]:
    return {
        "requestContext": {"authorizer": {"jwt": {"claims": {"sub": "user-123"}}}},
        "body": json.dumps(body) if body is not None else None,
        "queryStringParameters": {"key": key} if key else {},
    }


def test_create_upload_returns_user_scoped_presigned_put(monkeypatch) -> None:
    monkeypatch.setenv("RAW_BUCKET", "raw")
    client = FakeS3()

    response = dashboard_api.create_upload(
        _event(body={"filename": "customers.csv", "size": 12}), client
    )

    payload = json.loads(response["body"])
    assert response["statusCode"] == 201
    assert payload["key"].startswith("uploads/user-123/")
    assert client.presigned[0]["operation"] == "put_object"
    # A real URL, because the limit only holds if the length is in the signature.
    signer = boto3.client(
        "s3", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x",
        config=Config(signature_version="s3v4"),
    )
    params = client.presigned[0]["Params"]
    assert params["ContentLength"] == 12
    assert "content-length" in signer.generate_presigned_url("put_object", Params=params)


@pytest.mark.parametrize("size", [0, -1, dashboard_api.MAX_UPLOAD_BYTES + 1])
def test_create_upload_refuses_sizes_outside_the_limit(size) -> None:
    client = FakeS3()
    with pytest.raises(ValueError, match="Upload size"):
        dashboard_api.create_upload(_event(body={"filename": "a.csv", "size": size}), client)
    assert client.presigned == []


def test_status_returns_processing_when_manifest_is_not_written(monkeypatch) -> None:
    monkeypatch.setenv("METADATA_BUCKET", "metadata")
    monkeypatch.setenv("METADATA_PREFIX", "metadata")

    response = dashboard_api.get_status(
        _event(key="uploads/user-123/input.csv"), FakeS3()
    )

    assert json.loads(response["body"])["status"] == "PROCESSING"


@pytest.mark.parametrize("reasons", [{"email is not valid": 1}, None])
def test_status_returns_counts_and_presigned_downloads(monkeypatch, reasons) -> None:
    monkeypatch.setenv("METADATA_BUCKET", "metadata")
    monkeypatch.setenv("METADATA_PREFIX", "metadata")
    client = FakeS3(
        {
            "phase1_batch_id": "batch-1",
            "source_filename": "input.csv",
            "phase1_processed_timestamp": "2026-07-21T00:00:00Z",
            "total_records": 3,
            "valid_records": 2,
            "invalid_records": 1,
            **({"rejection_reasons": reasons} if reasons else {}),
            "clean_bucket": "clean",
            "clean_key": "uploads/user-123/input.csv",
            "rejected_bucket": "rejected",
            "rejected_key": "uploads/user-123/input.csv",
        }
    )

    response = dashboard_api.get_status(
        _event(key="uploads/user-123/input.csv"), client
    )

    payload = json.loads(response["body"])
    assert payload["status"] == "COMPLETE"
    assert payload["valid_records"] == 2
    assert payload["rejection_reasons"] == (reasons or {})
    assert set(payload["downloads"]) == {"clean", "rejected"}


def test_status_rejects_another_users_key() -> None:
    response = dashboard_api.get_status(
        _event(key="uploads/other-user/input.csv"), FakeS3()
    )

    assert response["statusCode"] == 403


@pytest.mark.parametrize(
    ("marker", "expected"),
    [
        (None, "WAITING"),
        (("batches", {"records_written": 2}), "READY"),
        (("skipped", {"status": "QUARANTINED"}), "QUARANTINED"),
        (("skipped", {"status": "EMPTY"}), "EMPTY"),
    ],
)
def test_curation_uses_only_the_owned_upload_manifest(monkeypatch, marker, expected) -> None:
    monkeypatch.setenv("METADATA_BUCKET", "metadata")
    monkeypatch.setenv("METADATA_PREFIX", "metadata")
    monkeypatch.setenv("GLUE_JOB_NAME", "transform")
    objects = {
        "metadata/uploads/user-123/input.csv.json": {"phase1_batch_id": "batch-1"},
        "serving/batches/unrelated-batch.json": {"records_written": 30},
    }
    if marker:
        prefix, value = marker
        objects[f"serving/{prefix}/batch-1.json"] = value

    class BatchS3(FakeS3):
        def get_object(self, *, Bucket, Key):
            assert Bucket == "metadata"
            if Key not in objects:
                raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
            return {"Body": io.BytesIO(json.dumps(objects[Key]).encode())}

    client = BatchS3()
    event = _event(key="uploads/user-123/input.csv")
    event["queryStringParameters"]["stage"] = "curation"
    response = dashboard_api.get_status(event, client)
    assert json.loads(response["body"]) == {"curation": expected}
    assert client.presigned == []

    event["queryStringParameters"]["key"] = "uploads/other-user/input.csv"
    assert dashboard_api.get_status(event, client)["statusCode"] == 403


@pytest.mark.parametrize("configured", [False, True])
def test_pipeline_only_lists_warehouse_when_configured(monkeypatch, configured) -> None:
    monkeypatch.setattr(portal_api, "_manifests", lambda _event, _s3: [])
    monkeypatch.setenv("AURORA_CLUSTER_ARN", "cluster")
    monkeypatch.setenv("AURORA_SECRET_ARN", "secret" if configured else "")

    components = portal_api.pipeline({}, None)["components"]
    assert any(component["service"] == "Amazon RDS" for component in components) == configured
    if not configured:
        assert portal_api.warehouse({}, None)["state"] == "NOT_CONFIGURED"


def test_warehouse_wake_up_is_not_cached_as_a_failure(monkeypatch) -> None:
    monkeypatch.setenv("AURORA_CLUSTER_ARN", "cluster")
    monkeypatch.setenv("AURORA_SECRET_ARN", "secret")
    monkeypatch.setattr(portal_api, "_CACHE", {})

    class DataApi:
        calls = 0

        def execute_statement(self, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                raise ClientError({"Error": {"Code": "DatabaseResumingException"}}, "ExecuteStatement")
            return {"formattedRecords": "[]"}

    client = DataApi()
    monkeypatch.setattr(portal_api, "_client", lambda _: client)
    assert portal_api.warehouse({}, None)["state"] == "RESUMING"
    assert portal_api.warehouse({}, None)["state"] == "READY"
    assert portal_api.warehouse({}, None)["state"] == "READY"
    assert client.calls == 3


def test_status_says_why_a_file_was_refused(monkeypatch) -> None:
    monkeypatch.setenv("METADATA_BUCKET", "metadata")
    monkeypatch.setenv("METADATA_PREFIX", "metadata")

    response = dashboard_api.get_status(
        _event(key="uploads/user-123/input.csv"), FakeS3(failure={"reason": "The file is empty"})
    )

    payload = json.loads(response["body"])
    assert (payload["status"], payload["reason"]) == ("FAILED", "The file is empty")
