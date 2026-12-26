"""Unit tests for the Lambda handler using a mocked S3 client."""

import importlib
import json

import pytest


handler = importlib.import_module("lambda.handler")


class _FakeBody:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self) -> bytes:
        return self._data


class _FakeS3Client:
    """Minimal stand-in for a boto3 S3 client."""

    def __init__(self, object_bytes: bytes) -> None:
        self._object_bytes = object_bytes
        self.puts: dict[tuple[str, str], bytes] = {}

    def get_object(self, Bucket: str, Key: str) -> dict:  # noqa: N803 - boto3 kwargs
        return {"Body": _FakeBody(self._object_bytes)}

    def put_object(self, Bucket: str, Key: str, Body: bytes, **_: object) -> None:  # noqa: N803
        self.puts[(Bucket, Key)] = Body


CSV_BYTES = (
    b"customer_id,name,email,sales\n"
    b"101,John,john@gmail.com,500\n"
    b"102,,mary@gmail.com,600\n"
    b"103,Sam,samgmail.com,700\n"
    b"104,Raj,raj@gmail.com,1000\n"
)


def _event(bucket: str = "dataflow-raw", key: str = "customers.csv") -> dict:
    return {
        "time": "2026-07-11T10:15:00Z",
        "detail": {"bucket": {"name": bucket}, "object": {"key": key}},
    }


class _FakeContext:
    aws_request_id = "request-123"


@pytest.fixture(autouse=True)
def _buckets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLEAN_BUCKET", "dataflow-clean")
    monkeypatch.setenv("REJECTED_BUCKET", "dataflow-rejected")
    monkeypatch.setenv("METADATA_BUCKET", "dataflow-metadata")
    monkeypatch.setenv("PHASE1_PIPELINE_VERSION", "1.1.0")


def _patch_client(monkeypatch: pytest.MonkeyPatch, client: _FakeS3Client) -> None:
    monkeypatch.setattr(handler.boto3, "client", lambda service: client)


def test_handler_returns_statistics(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeS3Client(CSV_BYTES)
    _patch_client(monkeypatch, client)

    stats = handler.lambda_handler(_event(), context=_FakeContext())

    assert stats == {"total_records": 4, "valid_records": 2, "invalid_records": 2}


def test_handler_writes_clean_and_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeS3Client(CSV_BYTES)
    _patch_client(monkeypatch, client)

    handler.lambda_handler(_event(), context=_FakeContext())

    clean = client.puts[("dataflow-clean", "customers.csv")].decode("utf-8")
    rejected = client.puts[("dataflow-rejected", "customers.csv")].decode("utf-8")
    assert "101,John" in clean and "104,Raj" in clean
    assert "102," in rejected and "103,Sam" in rejected
    assert rejected.splitlines()[0] == "customer_id,name,email,sales,rejection_reason"
    assert "rejection_reason" not in clean


def test_handler_writes_metadata_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeS3Client(CSV_BYTES)
    _patch_client(monkeypatch, client)

    handler.lambda_handler(_event(key="incoming/customers.csv"), context=_FakeContext())

    manifest_key = "metadata/incoming/customers.csv.json"
    manifest_body = client.puts[("dataflow-metadata", manifest_key)].decode("utf-8")
    manifest = json.loads(manifest_body)
    assert manifest["raw_key"] == "incoming/customers.csv"
    assert manifest["clean_key"] == "incoming/customers.csv"
    assert manifest["event_timestamp"] == "2026-07-11T10:15:00Z"
    assert manifest["source_filename"] == "customers.csv"
    assert manifest["lambda_request_id"] == "request-123"
    assert manifest["valid_records"] == 2
    assert manifest["invalid_records"] == 2
    assert manifest["rejection_reasons"] == {"name is missing": 1, "email is not valid": 1}
    assert manifest["phase1_batch_id"]


def test_handler_rejects_empty_object(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeS3Client(b"   ")
    _patch_client(monkeypatch, client)

    with pytest.raises(ValueError, match="empty"):
        handler.lambda_handler(_event(), context=_FakeContext())


def test_handler_rejects_malformed_event(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeS3Client(CSV_BYTES)
    _patch_client(monkeypatch, client)

    with pytest.raises(ValueError, match="detail"):
        handler.lambda_handler({}, context=_FakeContext())


def test_handler_requires_env_buckets(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeS3Client(CSV_BYTES)
    _patch_client(monkeypatch, client)
    monkeypatch.delenv("CLEAN_BUCKET", raising=False)

    with pytest.raises(ValueError, match="CLEAN_BUCKET"):
        handler.lambda_handler(_event(), context=_FakeContext())


@pytest.mark.parametrize(("body", "reason"), [
    (b"   ", "The file is empty"),
    (b"customer_id,name,sales\n1,Ann,5\n", "Missing required columns: email"),
    ("customer_id,name,email,sales\n1,Zoë,z@example.com,5\n".encode("cp1252"), "The file is not saved as UTF-8 text"),
])
def test_a_refused_file_leaves_its_reason_outside_the_manifests(monkeypatch, body, reason) -> None:
    client = _FakeS3Client(body)
    _patch_client(monkeypatch, client)

    with pytest.raises(ValueError):
        handler.lambda_handler(_event(key="uploads/u/a.csv"), context=_FakeContext())

    # Anything under metadata/ would start the Glue job on a file with no clean rows.
    assert list(client.puts) == [("dataflow-metadata", "failed/uploads/u/a.csv.json")]
    assert json.loads(client.puts.popitem()[1]) == {"reason": reason}
