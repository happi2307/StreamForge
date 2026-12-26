"""Every portal page must show a user only what they uploaded."""

from __future__ import annotations

import io
import json
from datetime import datetime, timezone

import pytest

import portal_api


ALICE_BATCH = "11111111-1111-4111-8111-111111111111"
BOB_BATCH = "22222222-2222-4222-8222-222222222222"


def _manifest(user: str, batch: str, rows: int) -> dict[str, object]:
    key = f"uploads/{user}/{user}-secret.csv"
    return {
        "phase1_batch_id": batch,
        "source_filename": f"{user}-secret.csv",
        "phase1_processed_timestamp": "2026-12-25T00:00:00Z",
        "total_records": rows,
        "valid_records": rows,
        "invalid_records": 0,
        "raw_key": key,
        "clean_key": key,
        "rejected_key": key,
    }


class LakeS3:
    """Two users' files, laid out the way the pipeline writes them."""

    def __init__(self) -> None:
        self.objects: dict[str, dict[str, bytes]] = {"athena": {"alice-query.csv": b"x"}}
        for user, batch, rows in (("alice", ALICE_BATCH, 3), ("bob", BOB_BATCH, 40)):
            key = f"uploads/{user}/{user}-secret.csv"
            for bucket in ("raw", "clean", "rejected"):
                self._put(bucket, key)
            body = json.dumps(_manifest(user, batch, rows)).encode()
            self._put("metadata", f"metadata/{key}.json", body)
            self._put("curated", f"customers-v3/year=2026/month=12/day=25/batch-{batch}/part-0.parquet")
            self._put("quarantine", f"q/reason=invalid_sales/year=2026/batch-{batch}/part-0.json")

    def _put(self, bucket: str, key: str, body: bytes = b"x") -> None:
        self.objects.setdefault(bucket, {})[key] = body

    def get_paginator(self, _operation: str) -> "LakeS3":
        return self

    def paginate(self, *, Bucket: str, Prefix: str = ""):
        stamp = datetime(2026, 12, 25, tzinfo=timezone.utc)
        yield {
            "Contents": [
                {"Key": key, "Size": len(body), "LastModified": stamp}
                for key, body in self.objects[Bucket].items()
                if key.startswith(Prefix)
            ]
        }

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, object]:
        return {"Body": io.BytesIO(self.objects[Bucket][Key])}

    def get_bucket_encryption(self, **_kwargs: object) -> dict[str, object]:
        raise KeyError

    def get_bucket_lifecycle_configuration(self, **_kwargs: object) -> dict[str, object]:
        return {"Rules": []}


def _event(user: str = "alice", **params: str) -> dict[str, object]:
    return {
        "requestContext": {"authorizer": {"jwt": {"claims": {"sub": user}}}},
        "queryStringParameters": params,
    }


@pytest.fixture(autouse=True)
def lake(monkeypatch) -> LakeS3:
    for zone, variable in portal_api.ZONES:
        monkeypatch.setenv(variable, "athena" if zone == "athena_results" else zone)
    monkeypatch.setenv("METADATA_PREFIX", "metadata")
    monkeypatch.setattr(portal_api, "_CACHE", {})
    return LakeS3()


@pytest.fixture
def athena(monkeypatch) -> list[str]:
    queries: list[str] = []
    monkeypatch.setattr(portal_api, "_run_athena", lambda query: queries.append(query) or [])
    return queries


ZONES = ("raw", "clean", "rejected", "metadata", "curated", "quarantine")
REQUESTS = [
    ("GET /api/dashboard", {}),
    ("GET /api/storage", {}),
    *[("GET /api/storage", {"zone": zone}) for zone in ZONES],
    ("GET /api/metadata", {}),
    ("GET /api/metadata", {"search": "bob"}),
    ("GET /api/lineage", {}),
    ("GET /api/lineage", {"batch_id": BOB_BATCH}),
    ("GET /api/pipeline", {}),
    ("GET /api/etl", {}),
]


@pytest.mark.parametrize(("route", "params"), REQUESTS)
def test_no_page_shows_another_users_files(lake, route, params) -> None:
    # Bob goes first, so a cache shared between users would leak too.
    portal_api.handle(route, _event("bob", **params), lake)
    payload = json.dumps(portal_api.handle(route, _event("alice", **params), lake))
    assert "bob" not in payload
    assert BOB_BATCH not in payload


def test_totals_count_only_the_users_own_rows(lake) -> None:
    assert portal_api.dashboard(_event("alice"), lake)["records_processed"] == 3
    assert portal_api.dashboard(_event("bob"), lake)["records_processed"] == 40
    zones = portal_api.storage(_event("alice"), lake)["zones"]
    assert {z["zone"]: z["object_count"] for z in zones} == dict.fromkeys(ZONES, 1)
    assert portal_api.etl(_event("alice"), lake)["curated"]["object_count"] == 1


def test_the_athena_results_zone_cannot_be_browsed(lake) -> None:
    with pytest.raises(ValueError, match="Unknown zone"):
        portal_api.storage(_event(zone="athena_results"), lake)


def test_analytics_queries_are_limited_to_the_users_batches(lake, athena) -> None:
    portal_api.analytics(_event("bob"), lake)
    athena.clear()
    portal_api.analytics(_event("alice"), lake)
    assert len(athena) == len(portal_api.ANALYTICS_QUERIES)
    for query in athena:
        assert f"WHERE phase1_batch_id IN ('{ALICE_BATCH}')" in query
        assert BOB_BATCH not in query


def test_analytics_runs_nothing_for_a_user_without_batches(lake, athena) -> None:
    payload = portal_api.analytics(_event("carol"), lake)
    assert payload["sections"] == {} and payload["errors"] == {}
    assert athena == []


def test_a_malformed_batch_id_never_reaches_the_query(lake, athena) -> None:
    manifest = _manifest("alice", "x') OR ('1'='1", 1)
    lake._put("metadata", "metadata/uploads/alice/odd.csv.json", json.dumps(manifest).encode())
    portal_api.analytics(_event("alice"), lake)
    assert athena and all("OR" not in q.split("WHERE")[1].split("GROUP")[0] for q in athena)


def test_a_user_whose_id_starts_with_another_id_stays_separate(lake) -> None:
    assert portal_api.metadata(_event("ali"), lake)["items"] == []


@pytest.mark.parametrize("event", [{}, {"requestContext": {"authorizer": {"jwt": {"claims": {}}}}}])
def test_a_request_without_a_user_is_refused(lake, event) -> None:
    with pytest.raises(ValueError, match="Authenticated user"):
        portal_api.dashboard(event, lake)
