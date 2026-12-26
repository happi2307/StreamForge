"""Every portal page must show a user only what they uploaded."""

from __future__ import annotations

import io
import json
import threading
from datetime import datetime, timezone

import pytest
from botocore.exceptions import ClientError, NoRegionError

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
    monkeypatch.setattr(portal_api, "_run_athena", lambda _client, query: queries.append(query) or [])
    monkeypatch.setattr(portal_api, "_client", lambda _service: None)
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


# -- Component health -------------------------------------------------------

class Aws:
    """CloudWatch and Glue with chosen readings; a missing reading means no data."""

    def __init__(self, readings=None, glue_state=None, error=None) -> None:
        self.readings, self.glue_state, self.error = readings or {}, glue_state, error
        self.metric_reads = 0

    def get_metric_data(self, *, MetricDataQueries, **_kwargs):
        self.metric_reads += 1
        if self.error:
            raise self.error
        results = []
        for query in MetricDataQueries:
            metric = query["MetricStat"]["Metric"]
            state = next((d["Value"] for d in metric["Dimensions"] if d["Name"] == "QueryState"), None)
            values = self.readings.get(state or (metric["Namespace"], metric["MetricName"]), [])
            results.append({"Id": query["Id"], "Values": values})
        return {"MetricDataResults": results}

    def get_job_runs(self, **_kwargs):
        if self.error:
            raise self.error
        return {"JobRuns": [{"JobRunState": self.glue_state}] if self.glue_state else []}


@pytest.fixture
def health(monkeypatch, lake):
    monkeypatch.setenv("PROCESSOR_FUNCTION_NAME", "processor")
    monkeypatch.setenv("EVENT_RULE_NAME", "uploads")
    monkeypatch.setenv("GLUE_JOB_NAME", "transform")
    monkeypatch.setenv("ATHENA_WORKGROUP", "phase3")
    monkeypatch.setenv("AURORA_CLUSTER_ARN", "arn:aws:rds:us-east-1:1:cluster:serving")
    monkeypatch.setenv("AURORA_SECRET_ARN", "secret")

    def read(aws: Aws) -> dict[str, tuple[str, str]]:
        portal_api._CACHE.clear()
        monkeypatch.setattr(portal_api, "_client", lambda _service: aws)
        components = portal_api.pipeline(_event(), lake)["components"]
        return {c["name"]: (c["status"], c["detail"]) for c in components}

    return read


def test_components_are_healthy_only_when_they_ran_without_failures(health) -> None:
    statuses = health(Aws({
        ("AWS/Lambda", "Invocations"): [2.0, 3.0],
        ("AWS/Events", "Invocations"): [5.0],
        "SUCCEEDED": [4.0],
        ("AWS/RDS", "ServerlessDatabaseCapacity"): [1.0, 0.0],
    }, glue_state="SUCCEEDED"))
    assert {status for status, _ in statuses.values()} == {"healthy"}
    assert statuses["Phase 1 Lambda"][1].startswith("5 runs")


def test_failures_are_shown_as_failing(health) -> None:
    statuses = health(Aws({
        ("AWS/Lambda", "Invocations"): [5.0],
        ("AWS/Lambda", "Errors"): [2.0],
        ("AWS/Events", "FailedInvocations"): [1.0],
        "SUCCEEDED": [3.0],
        "FAILED": [1.0],
    }, glue_state="FAILED"))
    assert statuses["Phase 1 Lambda"] == ("failing", "2 of 5 runs failed in the last 24 hours")
    assert statuses["EventBridge"][0] == "failing"
    assert statuses["Glue ETL"][0] == "failing"
    assert statuses["Athena"] == ("failing", "1 of 4 queries failed in the last 24 hours")


def test_quiet_components_are_idle(health) -> None:
    assert {status for status, _ in health(Aws()).values()} == {"idle"}


def test_a_glue_job_in_progress_is_running(health) -> None:
    assert health(Aws(glue_state="RUNNING"))["Glue ETL"][0] == "running"


@pytest.mark.parametrize("error", [
    ClientError({"Error": {"Code": "AccessDenied"}}, "GetMetricData"), NoRegionError(),
])
def test_unreadable_health_is_unknown_never_healthy(health, error) -> None:
    aws = Aws(error=error)
    assert {status for status, _ in health(aws).values()} == {"unknown"}
    assert aws.metric_reads == 1


def test_unconfigured_components_are_unknown(monkeypatch, health) -> None:
    monkeypatch.delenv("EVENT_RULE_NAME")
    monkeypatch.delenv("GLUE_JOB_NAME")
    statuses = health(Aws({("AWS/Lambda", "Invocations"): [1.0]}))
    assert statuses["EventBridge"][0] == statuses["Glue ETL"][0] == "unknown"
    assert statuses["Phase 1 Lambda"][0] == "healthy"


# -- Analytics and curated files --------------------------------------------

def test_analytics_queries_run_together_and_failures_are_retried(lake, monkeypatch) -> None:
    everyone = threading.Barrier(len(portal_api.ANALYTICS_QUERIES), timeout=5)
    failing = [True]

    def run(_client, query):
        everyone.wait()  # Breaks unless every query is running at once.
        if failing[0] and "LIMIT 10" in query:
            raise RuntimeError("throttled")
        return [{"revenue": "1"}]

    monkeypatch.setattr(portal_api, "_client", lambda _service: None)
    monkeypatch.setattr(portal_api, "_run_athena", run)

    first = portal_api.analytics(_event(), lake)
    assert first["errors"] == {"top_customers": "throttled"} and len(first["sections"]) == 3
    failing[0] = False
    assert portal_api.analytics(_event(), lake)["errors"] == {}
    monkeypatch.setattr(portal_api, "_run_athena", None)  # A complete result is served from the cache.
    assert len(portal_api.analytics(_event(), lake)["sections"]) == 4


def test_files_of_an_older_curated_table_are_not_counted(lake, monkeypatch) -> None:
    lake._put("curated", f"customers-v2/year=2026/month=12/day=25/batch-{ALICE_BATCH}/part-0.parquet")
    monkeypatch.setenv("CURATED_PREFIX", "customers-v3")
    assert portal_api.dashboard(_event(), lake)["curated_objects"] == 1
