"""Glue-compatible Phase 3 job for curated Parquet output and quarantine handling."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
from dataclasses import dataclass
from typing import Any

import boto3
from botocore.exceptions import ClientError

try:
    from jobs.transform_helpers import derive_partition_parts, should_fail_invalid_threshold, transform_record
    from shared.sales_rules import SALES_PRECISION, SALES_SCALE
except ImportError:  # pragma: no cover - used by Glue when helper modules are flat
    from sales_rules import SALES_PRECISION, SALES_SCALE
    from transform_helpers import derive_partition_parts, should_fail_invalid_threshold, transform_record


@dataclass(frozen=True)
class JobConfig:
    job_name: str
    input_bucket: str
    metadata_bucket: str
    curated_bucket: str
    quarantine_bucket: str
    input_prefix: str
    metadata_prefix: str
    curated_prefix: str
    quarantine_prefix: str
    database_name: str
    curated_table: str
    quarantine_table: str | None
    pipeline_version: str
    max_invalid_percent: float
    date_column: str | None
    environment: str
    metrics_namespace: str
    reprocess_all: bool = False


def _parse_args(argv: list[str] | None = None) -> JobConfig:
    parser = argparse.ArgumentParser()
    parser.add_argument("--JOB_NAME", default="")
    parser.add_argument("--INPUT_BUCKET", required=True)
    parser.add_argument("--METADATA_BUCKET", required=True)
    parser.add_argument("--CURATED_BUCKET", required=True)
    parser.add_argument("--QUARANTINE_BUCKET", required=True)
    parser.add_argument("--INPUT_PREFIX", default="")
    parser.add_argument("--METADATA_PREFIX", default="metadata")
    parser.add_argument("--CURATED_PREFIX", default="customers")
    parser.add_argument("--QUARANTINE_PREFIX", default="")
    parser.add_argument("--DATABASE_NAME", default="streamforge_clean_db")
    parser.add_argument("--CURATED_TABLE", default="customers_curated")
    parser.add_argument("--QUARANTINE_TABLE", default="")
    parser.add_argument("--PIPELINE_VERSION", default="3.0.0")
    parser.add_argument("--MAX_INVALID_PERCENT", type=float, default=10.0)
    parser.add_argument("--DATE_COLUMN", default="")
    parser.add_argument("--ENVIRONMENT", default="dev")
    parser.add_argument("--METRICS_NAMESPACE", default="StreamForge/Pipeline")
    # One-off backfill switch, for example after the curated table is versioned.
    parser.add_argument("--REPROCESS_ALL", choices=("true", "false"), default="false")
    args, _unknown = parser.parse_known_args(argv)
    return JobConfig(
        job_name=args.JOB_NAME,
        input_bucket=args.INPUT_BUCKET,
        metadata_bucket=args.METADATA_BUCKET,
        curated_bucket=args.CURATED_BUCKET,
        quarantine_bucket=args.QUARANTINE_BUCKET,
        input_prefix=args.INPUT_PREFIX.strip("/"),
        metadata_prefix=args.METADATA_PREFIX.strip("/"),
        curated_prefix=args.CURATED_PREFIX.strip("/"),
        quarantine_prefix=args.QUARANTINE_PREFIX.strip("/"),
        database_name=args.DATABASE_NAME,
        curated_table=args.CURATED_TABLE,
        quarantine_table=args.QUARANTINE_TABLE or None,
        pipeline_version=args.PIPELINE_VERSION,
        max_invalid_percent=args.MAX_INVALID_PERCENT,
        date_column=args.DATE_COLUMN or None,
        environment=args.ENVIRONMENT,
        metrics_namespace=args.METRICS_NAMESPACE,
        reprocess_all=args.REPROCESS_ALL == "true",
    )


def _list_manifest_keys(s3_client: Any, bucket: str, prefix: str) -> list[str]:
    manifest_keys: list[str] = []
    continuation_token: str | None = None

    while True:
        kwargs: dict[str, Any] = {"Bucket": bucket, "Prefix": f"{prefix}/"}
        if continuation_token:
            kwargs["ContinuationToken"] = continuation_token
        response = s3_client.list_objects_v2(**kwargs)
        contents = response.get("Contents", [])
        manifest_keys.extend(
            item["Key"]
            for item in contents
            if item["Key"].endswith(".json") and not item["Key"].endswith("/")
        )
        if not response.get("IsTruncated"):
            break
        continuation_token = response.get("NextContinuationToken")

    return sorted(manifest_keys)


def _read_json(s3_client: Any, bucket: str, key: str) -> dict[str, Any]:
    response = s3_client.get_object(Bucket=bucket, Key=key)
    return json.loads(response["Body"].read().decode("utf-8"))


def _read_csv_rows(s3_client: Any, bucket: str, key: str) -> list[dict[str, Any]]:
    response = s3_client.get_object(Bucket=bucket, Key=key)
    text = response["Body"].read().decode("utf-8")
    return list(csv.DictReader(io.StringIO(text)))


def _curated_schema(record: dict[str, Any]) -> str:
    """Name each column's type instead of letting Spark infer it from the rows.

    Inferred decimals become DECIMAL(38, 18), which Athena rejects against the
    catalog's DECIMAL(18, 2).
    """
    sales_type = f"decimal({SALES_PRECISION},{SALES_SCALE})"
    return ", ".join(
        f"`{name}` {sales_type if name == 'sales' else 'string'}" for name in record
    )


def _write_dataset(
    spark_session: Any,
    records: list[dict[str, Any]],
    *,
    destination: str,
    format_name: str,
) -> None:
    if not records:
        return
    if format_name == "parquet":
        frame = spark_session.createDataFrame(records, schema=_curated_schema(records[0]))
    else:
        frame = spark_session.createDataFrame(records)
    writer = frame.write.mode("overwrite")
    if format_name == "parquet":
        writer = writer.option("compression", "snappy")
    writer.format(format_name).save(destination)


def _list_object_keys(s3_client: Any, bucket: str, prefix: str) -> list[str]:
    keys: list[str] = []
    continuation_token: str | None = None
    while True:
        kwargs: dict[str, Any] = {"Bucket": bucket, "Prefix": prefix.strip("/") + "/"}
        if continuation_token:
            kwargs["ContinuationToken"] = continuation_token
        response = s3_client.list_objects_v2(**kwargs)
        keys.extend(item["Key"] for item in response.get("Contents", []))
        if not response.get("IsTruncated"):
            return sorted(keys)
        continuation_token = response["NextContinuationToken"]


def _records_checksum(records: list[dict[str, Any]]) -> str:
    digest = hashlib.sha256()
    for record in sorted(records, key=lambda item: str(item["customer_id"])):
        digest.update(f"{record['customer_id']}:{record['sales']};".encode("utf-8"))
    return digest.hexdigest()


def build_serving_batch_manifest(
    *,
    batch_id: str,
    source_manifest_key: str,
    source_manifest: dict[str, Any],
    curated_bucket: str,
    curated_object_keys: list[str],
    records: list[dict[str, Any]],
    pipeline_version: str,
) -> dict[str, Any]:
    """Build the immutable Phase 3 → Phase 5 hand-off manifest."""
    return {
        "phase3_batch_id": batch_id,
        "source_manifest_key": source_manifest_key,
        "source_filename": source_manifest["source_filename"],
        "source_checksum": _records_checksum(records),
        "curated_bucket": curated_bucket,
        "curated_object_keys": curated_object_keys,
        "records_written": len(records),
        "pipeline_version": pipeline_version,
    }


def _register_partition(glue: Any, config: JobConfig, parts: dict[str, str], location: str) -> None:
    table = {"DatabaseName": config.database_name, "TableName": config.curated_table}
    descriptor = glue.get_table(DatabaseName=config.database_name, Name=config.curated_table)["Table"]["StorageDescriptor"]
    values = [parts[column] for column in ("year", "month", "day")]
    try:
        glue.create_partition(
            **table,
            PartitionInput={
                "Values": values,
                "StorageDescriptor": {**descriptor, "Location": location},
            },
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "AlreadyExistsException":
            raise
        existing = glue.get_partition(**table, PartitionValues=values)["Partition"]["StorageDescriptor"]["Location"]
        if existing.rstrip("/") != location.rstrip("/"):
            raise RuntimeError(f"Catalog partition points to {existing}, expected {location}") from exc


def _publish_pipeline_metrics(
    cloudwatch_client: Any, config: JobConfig, stats: dict[str, int]
) -> None:
    """Publish batch-level quality metrics without including customer data."""
    dimensions = [
        {"Name": "Environment", "Value": config.environment},
        {"Name": "JobName", "Value": config.job_name},
    ]
    cloudwatch_client.put_metric_data(
        Namespace=config.metrics_namespace,
        MetricData=[
            {
                "MetricName": "RowsRead",
                "Dimensions": dimensions,
                "Unit": "Count",
                "Value": stats["rows_read"],
            },
            {
                "MetricName": "RowsWritten",
                "Dimensions": dimensions,
                "Unit": "Count",
                "Value": stats["rows_written"],
            },
            {
                "MetricName": "RowsQuarantined",
                "Dimensions": dimensions,
                "Unit": "Count",
                "Value": stats["rows_quarantined"],
            },
        ],
    )


def run_job(config: JobConfig) -> dict[str, int]:
    """Execute the Phase 3 transformation job."""
    from pyspark.sql import SparkSession

    spark = SparkSession.builder.appName("streamforge-phase3").getOrCreate()
    s3_client = boto3.client("s3")
    glue = boto3.client("glue")
    completed = set() if config.reprocess_all else {
        key for prefix in ("serving/batches", "serving/skipped")
        for key in _list_object_keys(s3_client, config.metadata_bucket, prefix)
    }
    stats = {"rows_read": 0, "rows_written": 0, "rows_quarantined": 0}
    failed_batches = []

    for manifest_key in _list_manifest_keys(
        s3_client, config.metadata_bucket, config.metadata_prefix
    ):
        manifest = _read_json(s3_client, config.metadata_bucket, manifest_key)
        if config.input_prefix and not manifest["clean_key"].startswith(
            f"{config.input_prefix}/"
        ):
            continue
        batch_id = str(manifest["phase1_batch_id"])
        ready_key = f"serving/batches/{batch_id}.json"
        skipped_key = f"serving/skipped/{batch_id}.json"
        if ready_key in completed or skipped_key in completed:
            continue
        if not batch_id or not all(char.isascii() and (char.isalnum() or char in "-_") for char in batch_id):
            raise ValueError("Invalid Phase 1 batch ID")

        rows = _read_csv_rows(s3_client, config.input_bucket, manifest["clean_key"])
        parts = derive_partition_parts(manifest["event_timestamp"])
        partition = "/".join(f"{key}={value}" for key, value in parts.items())
        batch_curated: list[dict[str, Any]] = []
        batch_quarantined: list[dict[str, Any]] = []
        for row in rows:
            curated, quarantined = transform_record(
                row,
                manifest,
                pipeline_version=config.pipeline_version,
                date_column=config.date_column,
                phase3_batch_id=batch_id,
            )
            if curated is not None:
                batch_curated.append({key: value for key, value in curated.items() if key not in parts})
            if quarantined is not None:
                batch_quarantined.append(quarantined)

        for reason in sorted({row["reason"] for row in batch_quarantined}):
            prefix = f"{config.quarantine_prefix}/reason={reason}/{partition}/batch-{batch_id}".strip("/")
            _write_dataset(
                spark, [row for row in batch_quarantined if row["reason"] == reason],
                destination=f"s3://{config.quarantine_bucket}/{prefix}/", format_name="json",
            )

        stats["rows_read"] += len(rows)
        stats["rows_quarantined"] += len(batch_quarantined)
        failed = should_fail_invalid_threshold(len(batch_quarantined), len(rows), config.max_invalid_percent)
        if failed:
            failed_batches.append(batch_id)
        if failed or not batch_curated:
            manifest_key = skipped_key
            batch_manifest = {"phase3_batch_id": batch_id, "status": "QUARANTINED" if failed else "EMPTY"}
        else:
            partition_prefix = f"{config.curated_prefix}/{partition}".strip("/")
            batch_prefix = f"{partition_prefix}/batch-{batch_id}"
            _write_dataset(
                spark,
                batch_curated,
                destination=f"s3://{config.curated_bucket}/{batch_prefix}/",
                format_name="parquet",
            )
            object_keys = [key for key in _list_object_keys(s3_client, config.curated_bucket, batch_prefix)
                           if key.endswith(".parquet") and not any(part.startswith(("_", ".")) for part in key.split("/"))]
            if not object_keys:
                raise RuntimeError(f"Phase 3 batch {batch_id} wrote no Parquet files")
            _register_partition(glue, config, parts, f"s3://{config.curated_bucket}/{partition_prefix}/")
            batch_manifest = build_serving_batch_manifest(
                batch_id=batch_id,
                source_manifest_key=manifest_key,
                source_manifest=manifest,
                curated_bucket=config.curated_bucket,
                curated_object_keys=object_keys,
                records=batch_curated,
                pipeline_version=config.pipeline_version,
            )
            manifest_key = ready_key
            stats["rows_written"] += len(batch_curated)

        # The durable completion marker also triggers the loader for a ready batch.
        s3_client.put_object(
            Bucket=config.metadata_bucket,
            Key=manifest_key,
            Body=json.dumps(batch_manifest, sort_keys=True).encode("utf-8"),
            ContentType="application/json",
        )
        completed.add(manifest_key)

    _publish_pipeline_metrics(boto3.client("cloudwatch"), config, stats)
    if failed_batches:
        raise RuntimeError(f"Invalid-row threshold exceeded for batches: {', '.join(failed_batches)}")
    return stats


def main(argv: list[str] | None = None) -> int:
    config = _parse_args(argv)
    stats = run_job(config)
    print(json.dumps(stats, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    main()
