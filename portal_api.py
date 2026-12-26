"""Read-only endpoints backing the StreamForge portal pages.

Kept separate from dashboard_api so the upload path -- the one thing that must
not break -- stays small and easy to review. dashboard_api.lambda_handler
delegates here for every `GET /api/*` route and wraps the returned payload.

Every handler returns a plain dict and raises ValueError for bad input; HTTP
shaping is dashboard_api's job.

Batches, objects and customer figures are limited to the signed-in user's own
uploads. Component health, Glue runs, alarms and the warehouse schema describe
the platform and are the same for everyone.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

import boto3
from botocore.exceptions import BotoCoreError, ClientError


# Warm containers reuse these, so a page revisit costs no AWS calls.
CACHE_TTL_SECONDS = 60
_CACHE: dict[str, tuple[float, Any]] = {}

# Cap the manifest scan so a large metadata bucket cannot blow the Lambda's
# memory or the API Gateway timeout.
MAX_MANIFESTS = 500
MAX_LIST_KEYS = 1000
# Curated objects are laid out by date, so finding one user's means scanning
# everyone's. This bounds that scan.
MAX_SCANNED_KEYS = 20_000
ATHENA_TIMEOUT_SECONDS = 12

# Lake zone name -> environment variable holding its bucket name.
ZONES: tuple[tuple[str, str], ...] = (
    ("raw", "RAW_BUCKET"),
    ("clean", "CLEAN_BUCKET"),
    ("rejected", "REJECTED_BUCKET"),
    ("metadata", "METADATA_BUCKET"),
    ("curated", "CURATED_BUCKET"),
    ("quarantine", "QUARANTINE_BUCKET"),
    ("athena_results", "ATHENA_RESULTS_BUCKET"),
)

ZONE_PURPOSE = {
    "raw": "Untrusted CSV landing zone. Writes here trigger the pipeline.",
    "clean": "Rows that passed every validation rule.",
    "rejected": "Rows that failed validation, kept for audit.",
    "metadata": "One lineage manifest per processed batch.",
    "curated": "Partitioned Parquet, ready for Athena.",
    "quarantine": "Rows the Glue transform could not process.",
    "athena_results": "Encrypted query output.",
}


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _cached(key: str, producer: Callable[[], Any], ttl: int = CACHE_TTL_SECONDS) -> Any:
    hit = _CACHE.get(key)
    now = time.time()
    if hit and now < hit[0]:
        return hit[1]
    # Entries are per user, so drop stale ones instead of keeping them for good.
    for stale in [k for k, (expires, _) in _CACHE.items() if expires <= now]:
        del _CACHE[stale]
    value = producer()
    _CACHE[key] = (now + ttl, value)
    return value


def _client(service: str) -> Any:
    return boto3.client(service)


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return value


def user_prefix(event: dict[str, Any]) -> str:
    """The S3 prefix that holds everything the signed-in user uploaded."""
    try:
        claims = event["requestContext"]["authorizer"]["jwt"]["claims"]
    except KeyError as exc:
        raise ValueError("Authenticated user claims are required") from exc
    subject = str(claims.get("sub", "")).strip()
    if not subject:
        raise ValueError("Authenticated user subject is required")
    return f"uploads/{subject}/"


# ---------------------------------------------------------------------------
# Shared readers
# ---------------------------------------------------------------------------

def _list_objects(
    s3: Any, bucket: str, prefix: str = "", keep: Callable[[str], bool] = lambda _key: True
) -> list[dict[str, Any]]:
    """The objects under a prefix that *keep* accepts, capped at MAX_LIST_KEYS."""
    objects: list[dict[str, Any]] = []
    scanned = 0
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            scanned += 1
            if scanned > MAX_SCANNED_KEYS:
                return objects
            if not keep(item["Key"]):
                continue
            objects.append(
                {
                    "key": item["Key"],
                    "size": item["Size"],
                    "last_modified": _iso(item["LastModified"]),
                    "storage_class": item.get("StorageClass", "STANDARD"),
                }
            )
            if len(objects) >= MAX_LIST_KEYS:
                return objects
    return objects


def _manifests(event: dict[str, Any], s3: Any) -> list[dict[str, Any]]:
    """The signed-in user's Phase 1 lineage manifests, newest first."""
    owner = user_prefix(event)

    def load() -> list[dict[str, Any]]:
        bucket = _env("METADATA_BUCKET")
        prefix = _env("METADATA_PREFIX", "metadata").strip("/")
        if not bucket:
            return []

        records: list[dict[str, Any]] = []
        for item in _list_objects(s3, bucket, f"{prefix}/{owner}"):
            if not item["key"].endswith(".json") or len(records) >= MAX_MANIFESTS:
                continue
            try:
                body = s3.get_object(Bucket=bucket, Key=item["key"])["Body"].read()
                manifest = json.loads(body.decode("utf-8"))
            except (ClientError, json.JSONDecodeError, UnicodeDecodeError):
                # One unreadable manifest must not blank the whole page.
                continue
            manifest["_key"] = item["key"]
            records.append(manifest)

        records.sort(key=lambda m: str(m.get("phase1_processed_timestamp", "")), reverse=True)
        return records

    return _cached(f"manifests:{owner}", load)


def _batch_ids(event: dict[str, Any], s3: Any) -> set[str]:
    return {str(m["phase1_batch_id"]) for m in _manifests(event, s3) if m.get("phase1_batch_id")}


def _user_objects(event: dict[str, Any], s3: Any, zone: str, bucket: str) -> list[dict[str, Any]]:
    """The signed-in user's objects in one zone."""
    owner = user_prefix(event)
    if zone in {"curated", "quarantine"}:
        # Glue writes these by date, under a batch-<id> folder.
        batches = _batch_ids(event, s3)
        if not batches:
            return []

        def owned(key: str) -> bool:
            return any(part.startswith("batch-") and part[6:] in batches for part in key.split("/"))

        # Older versions of the curated table keep their files beside the current one.
        prefix = _env("CURATED_PREFIX").strip("/") if zone == "curated" else ""
        return _list_objects(s3, bucket, f"{prefix}/" if prefix else "", keep=owned)
    if zone == "metadata":
        return _list_objects(s3, bucket, f"{_env('METADATA_PREFIX', 'metadata').strip('/')}/{owner}")
    return _list_objects(s3, bucket, owner)


def _zone_buckets() -> dict[str, str]:
    """Configured zones, except Athena results, whose files have no owner."""
    return {zone: _env(var) for zone, var in ZONES if _env(var) and zone != "athena_results"}


# ---------------------------------------------------------------------------
# GET /api/storage
# ---------------------------------------------------------------------------

def _bucket_encryption(s3: Any, bucket: str) -> str:
    try:
        rules = s3.get_bucket_encryption(Bucket=bucket)["ServerSideEncryptionConfiguration"]["Rules"]
        algorithm = rules[0]["ApplyServerSideEncryptionByDefault"]["SSEAlgorithm"]
        return {"aws:kms": "SSE-KMS", "AES256": "SSE-S3"}.get(algorithm, algorithm)
    except (ClientError, KeyError, IndexError):
        return "unknown"


def _bucket_lifecycle(s3: Any, bucket: str) -> str:
    try:
        rules = s3.get_bucket_lifecycle_configuration(Bucket=bucket)["Rules"]
    except ClientError:
        return "none"
    enabled = [r for r in rules if r.get("Status") == "Enabled"]
    return f"{len(enabled)} rule{'s' if len(enabled) != 1 else ''}" if enabled else "none"


def storage(event: dict[str, Any], s3: Any) -> dict[str, Any]:
    """The user's totals per zone, or their objects in one when `zone` is supplied."""
    params = event.get("queryStringParameters") or {}
    buckets = _zone_buckets()
    zone = str(params.get("zone", "")).strip()

    if zone:
        if zone not in buckets:
            raise ValueError(f"Unknown zone: {zone}")
        objects = _user_objects(event, s3, zone, buckets[zone])
        return {
            "zone": zone,
            "bucket": buckets[zone],
            "objects": sorted(objects, key=lambda o: o["last_modified"] or "", reverse=True)[:200],
            "truncated": len(objects) >= MAX_LIST_KEYS,
        }

    return {"zones": _zones(event, s3)}


def _zones(event: dict[str, Any], s3: Any) -> list[dict[str, Any]]:
    """The signed-in user's totals for every zone."""

    def load() -> list[dict[str, Any]]:
        zones = []
        for name, bucket in _zone_buckets().items():
            objects = _user_objects(event, s3, name, bucket)
            latest = max((o["last_modified"] or "" for o in objects), default=None)
            zones.append(
                {
                    "zone": name,
                    "bucket": bucket,
                    "purpose": ZONE_PURPOSE.get(name, ""),
                    "object_count": len(objects),
                    "total_bytes": sum(o["size"] for o in objects),
                    "latest_object": latest or None,
                    "encryption": _bucket_encryption(s3, bucket),
                    "lifecycle": _bucket_lifecycle(s3, bucket),
                    "partitioned": any("=" in o["key"] for o in objects),
                }
            )
        return zones

    return _cached(f"storage:{user_prefix(event)}", load)


# ---------------------------------------------------------------------------
# GET /api/dashboard
# ---------------------------------------------------------------------------

def dashboard(event: dict[str, Any], s3: Any) -> dict[str, Any]:
    manifests = _manifests(event, s3)
    zones = _zones(event, s3)
    by_zone = {z["zone"]: z for z in zones}

    total = sum(int(m.get("total_records", 0) or 0) for m in manifests)
    valid = sum(int(m.get("valid_records", 0) or 0) for m in manifests)
    invalid = sum(int(m.get("invalid_records", 0) or 0) for m in manifests)

    daily: dict[str, dict[str, int]] = defaultdict(lambda: {"files": 0, "valid": 0, "invalid": 0})
    for manifest in manifests:
        stamp = str(manifest.get("phase1_processed_timestamp", ""))[:10]
        if not stamp:
            continue
        bucket = daily[stamp]
        bucket["files"] += 1
        bucket["valid"] += int(manifest.get("valid_records", 0) or 0)
        bucket["invalid"] += int(manifest.get("invalid_records", 0) or 0)

    series = [{"date": day, **counts} for day, counts in sorted(daily.items())]

    return {
        "files_processed": len(manifests),
        "records_processed": total,
        "valid_records": valid,
        "failed_records": invalid,
        "success_rate": round(valid / total * 100, 1) if total else None,
        "curated_objects": by_zone.get("curated", {}).get("object_count", 0),
        "quarantined_objects": by_zone.get("quarantine", {}).get("object_count", 0),
        "storage_bytes": sum(z["total_bytes"] for z in zones),
        "storage_by_zone": [
            {"zone": z["zone"], "bytes": z["total_bytes"], "objects": z["object_count"]} for z in zones
        ],
        "daily": series,
        "latest_batch": manifests[0] if manifests else None,
    }


# ---------------------------------------------------------------------------
# GET /api/metadata
# ---------------------------------------------------------------------------

def metadata(event: dict[str, Any], s3: Any) -> dict[str, Any]:
    params = event.get("queryStringParameters") or {}
    search = str(params.get("search", "")).strip().lower()
    status = str(params.get("status", "")).strip().lower()

    try:
        limit = max(1, min(200, int(params.get("limit", 50))))
        offset = max(0, int(params.get("offset", 0)))
    except (TypeError, ValueError) as exc:
        raise ValueError("limit and offset must be integers") from exc

    rows = []
    for manifest in _manifests(event, s3):
        invalid = int(manifest.get("invalid_records", 0) or 0)
        row = {
            "batch_id": manifest.get("phase1_batch_id"),
            "pipeline_version": manifest.get("phase1_pipeline_version"),
            "source_filename": manifest.get("source_filename"),
            "processed_timestamp": manifest.get("phase1_processed_timestamp"),
            "total_records": manifest.get("total_records"),
            "valid_records": manifest.get("valid_records"),
            "invalid_records": invalid,
            "execution_duration_ms": manifest.get("execution_duration_ms"),
            "raw_key": manifest.get("raw_key"),
            "clean_key": manifest.get("clean_key"),
            "rejected_key": manifest.get("rejected_key"),
            "validation_status": "CLEAN" if invalid == 0 else "PARTIAL",
        }
        if status and row["validation_status"].lower() != status:
            continue
        if search and search not in json.dumps(row, default=str).lower():
            continue
        rows.append(row)

    return {"total": len(rows), "offset": offset, "limit": limit, "items": rows[offset:offset + limit]}


# ---------------------------------------------------------------------------
# GET /api/lineage
# ---------------------------------------------------------------------------

def lineage(event: dict[str, Any], s3: Any) -> dict[str, Any]:
    """The pipeline graph, annotated with real counts from the manifests."""
    params = event.get("queryStringParameters") or {}
    batch_id = str(params.get("batch_id", "")).strip()

    manifests = _manifests(event, s3)
    selected = next((m for m in manifests if m.get("phase1_batch_id") == batch_id), None) if batch_id else None
    if selected is None and manifests:
        selected = manifests[0]

    zones = {z["zone"]: z for z in _zones(event, s3)}
    totals = {
        "total": sum(int(m.get("total_records", 0) or 0) for m in manifests),
        "valid": sum(int(m.get("valid_records", 0) or 0) for m in manifests),
        "invalid": sum(int(m.get("invalid_records", 0) or 0) for m in manifests),
    }

    def zone_count(name: str) -> int:
        return zones.get(name, {}).get("object_count", 0)

    stages = [
        {
            "id": "upload",
            "label": "CSV upload",
            "purpose": "A signed-in user uploads a CSV through a presigned S3 PUT. The browser never holds AWS credentials.",
            "input": "Local CSV file",
            "output": f"s3://{zones.get('raw', {}).get('bucket', 'raw')}/uploads/",
            "records": totals["total"],
            "unit": "records",
            "transformations": ["Filename sanitised", "Size capped at 10 MB", "Content-type pinned to text/csv"],
        },
        {
            "id": "raw",
            "label": "Raw zone",
            "purpose": "Immutable landing area. Objects are versioned and encrypted with the project KMS key.",
            "input": "Presigned upload",
            "output": "EventBridge Object Created event",
            "records": zone_count("raw"),
            "unit": "objects",
            "transformations": ["SSE-KMS applied", "Version recorded"],
        },
        {
            "id": "validation",
            "label": "Validation Lambda",
            "purpose": "Applies the five row rules and splits the batch into clean and rejected outputs.",
            "input": "Raw CSV object",
            "output": "Clean rows, rejected rows, lineage manifest",
            "records": totals["total"],
            "unit": "records",
            "duration_ms": selected.get("execution_duration_ms") if selected else None,
            "transformations": [
                "customer_id present",
                "name present",
                "email matches pattern",
                "sales is an amount with at most two decimals",
                "duplicate customer_id rejected after first valid row",
            ],
        },
        {
            "id": "clean",
            "label": "Clean zone",
            "purpose": "Rows that passed every rule, ready for cataloguing and transformation.",
            "input": "Validated rows",
            "output": "Glue crawler input",
            "records": totals["valid"],
            "unit": "records",
            "transformations": [],
        },
        {
            "id": "etl",
            "label": "Glue ETL",
            "purpose": "Business transforms, categorisation and Parquet conversion.",
            "input": "Clean CSV",
            "output": "Curated Parquet and quarantined rows",
            "records": None,
            "transformations": ["sales_category derived", "Snappy Parquet", "Partitioned by year/month/day"],
        },
        {
            "id": "curated",
            "label": "Curated zone",
            "purpose": "Analytics-ready Parquet, partitioned for cheap Athena scans.",
            "input": "Transformed rows",
            "output": "Athena table and serving-layer load",
            "records": zone_count("curated"),
            "unit": "objects",
            "transformations": [],
        },
        {
            "id": "athena",
            "label": "Athena",
            "purpose": "SQL over the curated dataset through the Glue Data Catalog.",
            "input": "Curated Parquet",
            "output": "Query results",
            "records": None,
            "transformations": [],
        },
        {
            "id": "portal",
            "label": "This portal",
            "purpose": "Reads every layer above to present the platform without the AWS console.",
            "input": "S3, Glue, Athena, CloudWatch",
            "output": "Dashboards",
            "records": None,
            "transformations": [],
        },
    ]

    return {
        "batch_id": selected.get("phase1_batch_id") if selected else None,
        "source_filename": selected.get("source_filename") if selected else None,
        "stages": stages,
        "available_batches": [
            {"batch_id": m.get("phase1_batch_id"), "source_filename": m.get("source_filename"),
             "processed_timestamp": m.get("phase1_processed_timestamp")}
            for m in manifests[:25]
        ],
    }


# ---------------------------------------------------------------------------
# GET /api/metrics
# ---------------------------------------------------------------------------

def _metric_query(ident: str, namespace: str, name: str, dimensions: dict[str, str], stat: str) -> dict[str, Any]:
    return {
        "Id": ident,
        "MetricStat": {
            "Metric": {
                "Namespace": namespace,
                "MetricName": name,
                "Dimensions": [{"Name": k, "Value": v} for k, v in dimensions.items()],
            },
            "Period": 3600,
            "Stat": stat,
        },
        "ReturnData": True,
    }


def metrics(event: dict[str, Any], _s3: Any) -> dict[str, Any]:
    def load() -> dict[str, Any]:
        cloudwatch = _client("cloudwatch")
        end = datetime.now(timezone.utc)
        start = end - timedelta(days=7)

        functions = [f for f in (_env("PROCESSOR_FUNCTION_NAME"), _env("DASHBOARD_FUNCTION_NAME")) if f]
        queries = []
        for index, function in enumerate(functions):
            for suffix, name, stat in (("inv", "Invocations", "Sum"), ("err", "Errors", "Sum"), ("dur", "Duration", "Average")):
                queries.append(_metric_query(f"f{index}{suffix}", "AWS/Lambda", name, {"FunctionName": function}, stat))

        series: list[dict[str, Any]] = []
        if queries:
            try:
                response = cloudwatch.get_metric_data(
                    MetricDataQueries=queries, StartTime=start, EndTime=end, ScanBy="TimestampAscending"
                )
                for result in response.get("MetricDataResults", []):
                    series.append(
                        {
                            "id": result["Id"],
                            "label": result.get("Label"),
                            "timestamps": [_iso(t) for t in result.get("Timestamps", [])],
                            "values": result.get("Values", []),
                        }
                    )
            except ClientError as exc:
                series = []
                _CACHE.pop("metrics", None)
                raise RuntimeError(
                    f"CloudWatch rejected the metric query: {exc.response.get('Error', {}).get('Code', 'unknown')}"
                ) from exc

        alarms = []
        try:
            for alarm in _client("cloudwatch").describe_alarms().get("MetricAlarms", []):
                alarms.append(
                    {
                        "name": alarm["AlarmName"],
                        "state": alarm["StateValue"],
                        "metric": alarm.get("MetricName"),
                        "updated": _iso(alarm.get("StateUpdatedTimestamp")),
                        "description": alarm.get("AlarmDescription"),
                    }
                )
        except ClientError:
            alarms = []

        return {
            "window_days": 7,
            "functions": functions,
            "series": series,
            "alarms": sorted(alarms, key=lambda a: (a["state"] != "ALARM", a["name"])),
        }

    return _cached("metrics", load, ttl=120)


# ---------------------------------------------------------------------------
# GET /api/pipeline
# ---------------------------------------------------------------------------

HEALTH_WINDOW_HOURS = 24
# Component -> outcome -> (namespace, metric, dimensions, statistic). A component
# is judged on what it actually did, so nothing here defaults to healthy.
HealthMetrics = dict[str, dict[str, tuple[str, str, dict[str, str], str]]]


def _health_metrics() -> HealthMetrics:
    lambda_name = {"FunctionName": _env("PROCESSOR_FUNCTION_NAME")}
    rule_name = {"RuleName": _env("EVENT_RULE_NAME")}
    workgroup = {"QueryType": "DML", "WorkGroup": _env("ATHENA_WORKGROUP")}
    cluster = {"DBClusterIdentifier": _env("AURORA_CLUSTER_ARN").rpartition(":")[2]}
    metrics: HealthMetrics = {
        "validator": {
            "runs": ("AWS/Lambda", "Invocations", lambda_name, "Sum"),
            "failures": ("AWS/Lambda", "Errors", lambda_name, "Sum"),
        },
        "events": {
            "runs": ("AWS/Events", "Invocations", rule_name, "Sum"),
            "failures": ("AWS/Events", "FailedInvocations", rule_name, "Sum"),
        },
        "athena": {
            outcome: ("AWS/Athena", "TotalExecutionTime", {"QueryState": state, **workgroup}, "SampleCount")
            for outcome, state in (("successes", "SUCCEEDED"), ("failures", "FAILED"))
        },
        "aurora": {"capacity": ("AWS/RDS", "ServerlessDatabaseCapacity", cluster, "Maximum")},
    }
    return {
        name: outcomes
        for name, outcomes in metrics.items()
        if all(all(dimensions.values()) for _, _, dimensions, _ in outcomes.values())
    }


def _health_counts() -> dict[str, dict[str, float]]:
    """Totals per component over the window, or nothing if CloudWatch is unreadable."""

    def load() -> dict[str, dict[str, float]]:
        wanted = _health_metrics()
        idents = {
            f"m{index}": pair
            for index, pair in enumerate((name, outcome) for name, m in wanted.items() for outcome in m)
        }
        if not idents:
            return {}
        end = datetime.now(timezone.utc)
        counts: dict[str, dict[str, float]] = {name: dict.fromkeys(m, 0.0) for name, m in wanted.items()}
        queries = []
        for ident, (name, outcome) in idents.items():
            namespace, metric, dimensions, stat = wanted[name][outcome]
            queries.append(_metric_query(ident, namespace, metric, dimensions, stat))
        response = _client("cloudwatch").get_metric_data(
            MetricDataQueries=queries,
            StartTime=end - timedelta(hours=HEALTH_WINDOW_HOURS),
            EndTime=end,
            ScanBy="TimestampDescending",
        )
        for result in response.get("MetricDataResults", []):
            name, outcome = idents[result["Id"]]
            values = result.get("Values", [])
            # Capacity is a level, so take the latest reading; the rest are counts.
            counts[name][outcome] = (values[0] if values else 0.0) if outcome == "capacity" else sum(values)
        return counts

    try:
        return _cached("health", load, ttl=120)
    except (ClientError, BotoCoreError, RuntimeError):
        return {}


def _run_health(runs: float, failures: float, noun: str) -> tuple[str, str]:
    window = f"in the last {HEALTH_WINDOW_HOURS} hours"
    if failures:
        return "failing", f"{failures:.0f} of {max(runs, failures):.0f} {noun} failed {window}"
    if runs:
        return "healthy", f"{runs:.0f} {noun} {window}, none failed"
    return "idle", f"No {noun} {window}"


def _component_health(counts: dict[str, float] | None, noun: str) -> dict[str, str]:
    if counts is None:
        return {"status": "unknown", "detail": "CloudWatch could not be read"}
    runs = counts["successes"] + counts["failures"] if "successes" in counts else counts["runs"]
    status, detail = _run_health(runs, counts["failures"], noun)
    return {"status": status, "detail": detail}


def _glue_health() -> dict[str, str]:
    job_name = _env("GLUE_JOB_NAME")
    if not job_name:
        return {"status": "unknown", "detail": "No Glue job is configured"}
    try:
        runs = _cached(
            "glue-latest",
            lambda: _client("glue").get_job_runs(JobName=job_name, MaxResults=1).get("JobRuns", []),
        )
    except (ClientError, BotoCoreError, RuntimeError):
        return {"status": "unknown", "detail": "Glue could not be read"}
    if not runs:
        return {"status": "idle", "detail": f"{job_name} has never run"}
    state = str(runs[0].get("JobRunState", "UNKNOWN"))
    if state in {"FAILED", "ERROR", "TIMEOUT", "EXPIRED"}:
        status = "failing"
    elif state == "SUCCEEDED":
        status = "healthy"
    elif state in {"STOPPED", "STOPPING"}:
        status = "idle"
    else:
        status = "running"
    return {"status": status, "detail": f"Latest run of {job_name}: {state.lower()}"}


def _aurora_health(counts: dict[str, float] | None) -> dict[str, str]:
    if counts is None:
        return {"status": "unknown", "detail": "CloudWatch could not be read"}
    if not counts["capacity"]:
        return {"status": "idle", "detail": "Paused at zero capacity; resumes on the next query"}
    return {"status": "healthy", "detail": f"Running at {counts['capacity']:g} capacity units"}


def pipeline(event: dict[str, Any], s3: Any) -> dict[str, Any]:
    manifests = _manifests(event, s3)
    total = sum(int(m.get("total_records", 0) or 0) for m in manifests)
    valid = sum(int(m.get("valid_records", 0) or 0) for m in manifests)

    # Read once: a failed read is not cached, and each retry eats into the timeout.
    health = _health_counts()
    durations = [float(m["execution_duration_ms"]) for m in manifests if m.get("execution_duration_ms")]

    components = [
        {
            "name": "Phase 1 Lambda",
            "service": "AWS Lambda",
            "role": "Validates and splits every uploaded CSV",
            **_component_health(health.get("validator"), "runs"),
        },
        {
            "name": "EventBridge",
            "service": "Amazon EventBridge",
            "role": "Routes raw-bucket object events to the validator",
            **_component_health(health.get("events"), "deliveries"),
        },
        {
            "name": "Glue ETL",
            "service": "AWS Glue",
            "role": "Business transforms and Parquet conversion",
            **_glue_health(),
        },
        {
            "name": "Athena",
            "service": "Amazon Athena",
            "role": "SQL over the curated dataset",
            **_component_health(health.get("athena"), "queries"),
        },
    ]
    if _env("AURORA_CLUSTER_ARN") and _env("AURORA_SECRET_ARN"):
        components.append({
            "name": "Aurora PostgreSQL",
            "service": "Amazon RDS",
            "role": "Relational serving layer, queried read-only by the Warehouse page",
            **_aurora_health(health.get("aurora")),
        })

    return {
        "components": components,
        "success_rate": round(valid / total * 100, 1) if total else None,
        "batches_processed": len(manifests),
        "average_duration_ms": round(sum(durations) / len(durations), 1) if durations else None,
        "latest_run": manifests[0].get("phase1_processed_timestamp") if manifests else None,
        "recent_batches": [
            {
                "batch_id": m.get("phase1_batch_id"),
                "source_filename": m.get("source_filename"),
                "processed_timestamp": m.get("phase1_processed_timestamp"),
                "total_records": m.get("total_records"),
                "valid_records": m.get("valid_records"),
                "invalid_records": m.get("invalid_records"),
                "duration_ms": m.get("execution_duration_ms"),
            }
            for m in manifests[:15]
        ],
    }


# ---------------------------------------------------------------------------
# GET /api/analytics
# ---------------------------------------------------------------------------

ANALYTICS_QUERIES = {
    "summary": "SELECT COUNT(*) AS records, COUNT(DISTINCT customer_id) AS customers, "
               "SUM(sales) AS revenue, AVG(sales) AS average_order FROM {table} WHERE {owned}",
    "by_category": "SELECT sales_category, COUNT(*) AS records, SUM(sales) AS revenue "
                   "FROM {table} WHERE {owned} GROUP BY sales_category ORDER BY revenue DESC",
    "by_day": "SELECT year, month, day, COUNT(*) AS records, SUM(sales) AS revenue "
              "FROM {table} WHERE {owned} GROUP BY year, month, day ORDER BY year, month, day",
    "top_customers": "SELECT customer_id, name, SUM(sales) AS revenue FROM {table} WHERE {owned} "
                     "GROUP BY customer_id, name ORDER BY revenue DESC LIMIT 10",
}


def _run_athena(athena: Any, query: str) -> list[dict[str, Any]]:
    workgroup = _env("ATHENA_WORKGROUP")
    database = _env("GLUE_DATABASE")
    if not workgroup or not database:
        raise RuntimeError("Athena is not configured for this environment")

    started = athena.start_query_execution(
        QueryString=query,
        QueryExecutionContext={"Database": database},
        WorkGroup=workgroup,
    )["QueryExecutionId"]

    deadline = time.time() + ATHENA_TIMEOUT_SECONDS
    while time.time() < deadline:
        execution = athena.get_query_execution(QueryExecutionId=started)["QueryExecution"]
        state = execution["Status"]["State"]
        if state == "SUCCEEDED":
            break
        if state in {"FAILED", "CANCELLED"}:
            reason = execution["Status"].get("StateChangeReason", state)
            raise RuntimeError(f"Athena query {state.lower()}: {reason}")
        time.sleep(0.4)
    else:
        raise RuntimeError("Athena query did not finish within the request budget")

    result = athena.get_query_results(QueryExecutionId=started, MaxResults=100)
    rows = result["ResultSet"]["Rows"]
    if not rows:
        return []

    headers = [c.get("VarCharValue", "") for c in rows[0]["Data"]]
    records = []
    for row in rows[1:]:
        values = [c.get("VarCharValue") for c in row["Data"]]
        records.append(dict(zip(headers, values)))
    return records


def analytics(event: dict[str, Any], s3: Any) -> dict[str, Any]:
    table = _env("CURATED_TABLE", "customers_curated")
    # These go into SQL text, so accept nothing but the UUIDs the validator writes.
    batches = sorted(b for b in _batch_ids(event, s3) if re.fullmatch(r"[0-9a-f-]{36}", b))
    if not batches:
        return {"table": table, "sections": {}, "errors": {}}
    owned = "phase1_batch_id IN ({})".format(", ".join(f"'{b}'" for b in batches))

    def load() -> dict[str, Any]:
        results: dict[str, Any] = {"table": table, "sections": {}, "errors": {}}
        athena = _client("athena")
        # Together, because one after another they can outlast the Lambda's timeout.
        with ThreadPoolExecutor(len(ANALYTICS_QUERIES)) as pool:
            running = {
                name: pool.submit(_run_athena, athena, template.format(table=f'"{table}"', owned=owned))
                for name, template in ANALYTICS_QUERIES.items()
            }
        for name, query in running.items():
            try:
                results["sections"][name] = query.result()
            except (RuntimeError, ClientError) as exc:
                # One failing query should not blank the whole dashboard.
                results["errors"][name] = str(exc)
        return results

    key = f"analytics:{user_prefix(event)}"
    result = _cached(key, load, ttl=300)
    if result["errors"]:
        _CACHE.pop(key, None)
    return result


# ---------------------------------------------------------------------------
# GET /api/warehouse
# ---------------------------------------------------------------------------

WAREHOUSE_QUERIES = {
    "tables": """
        SELECT table_schema, table_name,
               (SELECT COUNT(*) FROM information_schema.columns c
                 WHERE c.table_schema = t.table_schema AND c.table_name = t.table_name) AS column_count
        FROM information_schema.tables t
        WHERE table_type = 'BASE TABLE' AND table_schema NOT IN ('pg_catalog', 'information_schema')
        ORDER BY table_schema, table_name
    """,
    "columns": """
        SELECT table_schema, table_name, column_name, data_type, is_nullable
        FROM information_schema.columns
        WHERE table_schema NOT IN ('pg_catalog', 'information_schema')
        ORDER BY table_schema, table_name, ordinal_position
    """,
}


def warehouse(event: dict[str, Any], _s3: Any) -> dict[str, Any]:
    cluster_arn = _env("AURORA_CLUSTER_ARN")
    secret_arn = _env("AURORA_SECRET_ARN")
    database = _env("AURORA_DATABASE", "streamforge")

    if not cluster_arn or not secret_arn:
        return {
            "deployed": False,
            "state": "NOT_CONFIGURED",
            "reason": "Warehouse is not configured in this environment.",
        }

    def load() -> dict[str, Any]:
        data = _client("rds-data")
        sections: dict[str, Any] = {}
        for name, sql in WAREHOUSE_QUERIES.items():
            response = data.execute_statement(
                resourceArn=cluster_arn,
                secretArn=secret_arn,
                database=database,
                sql=sql,
                formatRecordsAs="JSON",
            )
            sections[name] = json.loads(response.get("formattedRecords", "[]"))
        return {"deployed": True, "state": "READY", "database": database, **sections}

    try:
        return _cached("warehouse", load, ttl=300)
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "unknown")
        if code == "DatabaseResumingException":
            return {"deployed": False, "state": "RESUMING"}
        return {
            "deployed": False,
            "state": "UNAVAILABLE",
            "reason": f"The Aurora Data API could not load the warehouse schema ({code}).",
        }


# ---------------------------------------------------------------------------
# GET /api/etl
# ---------------------------------------------------------------------------

def etl(event: dict[str, Any], s3: Any) -> dict[str, Any]:
    """Recent pipeline-wide Glue runs, plus the user's own curated output."""
    job_name = _env("GLUE_JOB_NAME")
    result: dict[str, Any] = {"job_name": job_name, "state": "UNKNOWN", "runs": []}

    if job_name:
        try:
            runs = _client("glue").get_job_runs(JobName=job_name, MaxResults=5).get("JobRuns", [])
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "unknown")
            return {**result, "state": "UNAVAILABLE", "reason": f"Glue rejected the request ({code})."}

        result["runs"] = [
            {
                "state": run.get("JobRunState"),
                "started": _iso(run.get("StartedOn")),
                "completed": _iso(run.get("CompletedOn")),
                "seconds": run.get("ExecutionTime"),
                "trigger": run.get("TriggerName"),
            }
            for run in runs
        ]
        result["state"] = result["runs"][0]["state"] if result["runs"] else "NEVER_RUN"

    buckets = _zone_buckets()
    for zone in ("curated", "quarantine"):
        if zone not in buckets:
            continue
        objects = _user_objects(event, s3, zone, buckets[zone])
        result[zone] = {
            "object_count": len(objects),
            "latest": max((o["last_modified"] or "" for o in objects), default=None) or None,
        }

    return result


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------

ROUTES: dict[str, Callable[[dict[str, Any], Any], dict[str, Any]]] = {
    "GET /api/dashboard": dashboard,
    "GET /api/storage": storage,
    "GET /api/metadata": metadata,
    "GET /api/lineage": lineage,
    "GET /api/metrics": metrics,
    "GET /api/pipeline": pipeline,
    "GET /api/analytics": analytics,
    "GET /api/warehouse": warehouse,
    "GET /api/etl": etl,
}


def handles(route_key: str) -> bool:
    return route_key in ROUTES


def handle(route_key: str, event: dict[str, Any], s3: Any) -> dict[str, Any]:
    return ROUTES[route_key](event, s3)
