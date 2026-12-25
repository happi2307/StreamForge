from __future__ import annotations

import dataclasses
import io
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jobs import transform_job
from jobs.transform_job import build_serving_batch_manifest


def test_serving_manifest_binds_one_batch_to_its_curated_objects() -> None:
    records = [
        {"customer_id": "102", "sales": 600},
        {"customer_id": "101", "sales": 500},
    ]

    manifest = build_serving_batch_manifest(
        batch_id="phase3-batch",
        source_manifest_key="metadata/incoming/customers.csv.json",
        source_manifest={"source_filename": "customers.csv"},
        curated_bucket="curated",
        curated_object_keys=["customers/year=2026/part-000.parquet"],
        records=records,
        pipeline_version="3.0.0",
    )

    assert manifest["phase3_batch_id"] == "phase3-batch"
    assert manifest["records_written"] == 2
    assert manifest["curated_object_keys"] == ["customers/year=2026/part-000.parquet"]
    assert manifest["source_checksum"]


def test_glue_retries_only_incomplete_batch_and_commits_parquet_manifest(monkeypatch):
    manifest = {
        "phase1_batch_id": "test-batch", "source_filename": "customers.csv",
        "event_timestamp": "2026-07-11T10:15:00Z", "clean_key": "customers.csv",
        "raw_key": "customers.csv",
    }
    objects = {
        ("metadata", "metadata/customers.csv.json"): json.dumps(manifest).encode(),
        ("clean", "customers.csv"): b"customer_id,name,email,sales\n101,John,john@example.com,500\n",
    }
    s3 = Mock()
    s3.list_objects_v2.side_effect = lambda Bucket, Prefix: {
        "Contents": [{"Key": key} for bucket, key in objects if bucket == Bucket and key.startswith(Prefix)]
    }
    s3.get_object.side_effect = lambda Bucket, Key: {"Body": io.BytesIO(objects[Bucket, Key])}
    s3.put_object.side_effect = lambda Bucket, Key, Body, **_: objects.update({(Bucket, Key): Body})
    glue = Mock()
    glue.get_table.return_value = {"Table": {"StorageDescriptor": {"Columns": []}}}
    glue.create_partition.side_effect = [RuntimeError("catalog temporarily unavailable"), {}, {}]
    clients = {"s3": s3, "glue": glue, "cloudwatch": Mock()}
    monkeypatch.setattr(transform_job.boto3, "client", clients.__getitem__)

    spark = Mock()
    writer = spark.createDataFrame.return_value.write.mode.return_value.option.return_value.format.return_value

    def save(destination):
        prefix = destination.removeprefix("s3://curated/")
        for name in ("part-000.parquet", "_SUCCESS"):
            objects["curated", prefix + name] = b""

    writer.save.side_effect = save
    monkeypatch.setitem(sys.modules, "pyspark.sql", SimpleNamespace(
        SparkSession=SimpleNamespace(builder=SimpleNamespace(appName=lambda _: SimpleNamespace(getOrCreate=lambda: spark)))
    ))
    config = transform_job._parse_args([
        "--INPUT_BUCKET", "clean", "--METADATA_BUCKET", "metadata",
        "--CURATED_BUCKET", "curated", "--QUARANTINE_BUCKET", "quarantine",
    ])
    ready_key = ("metadata", "serving/batches/test-batch.json")

    with pytest.raises(RuntimeError, match="catalog temporarily unavailable"):
        transform_job.run_job(config)
    assert ready_key not in objects
    assert transform_job.run_job(config)["rows_written"] == 1
    assert transform_job.run_job(config)["rows_written"] == 0
    assert "`sales` decimal(18,2)" in spark.createDataFrame.call_args.kwargs["schema"]

    assert writer.save.call_count == 2
    assert writer.save.call_args_list[0] == writer.save.call_args_list[1]
    spark.createDataFrame.return_value.write.mode.assert_called_with("overwrite")
    ready = json.loads(objects[ready_key])
    assert ready["records_written"] == 1
    assert ready["curated_object_keys"] == ["customers/year=2026/month=07/day=11/batch-test-batch/part-000.parquet"]
    partition = glue.create_partition.call_args.kwargs["PartitionInput"]
    assert partition["Values"] == ["2026", "07", "11"]
    assert partition["StorageDescriptor"]["Location"] == "s3://curated/customers/year=2026/month=07/day=11/"

    # A backfill ignores the completion marker and writes the batch again.
    backfill = dataclasses.replace(config, reprocess_all=True)
    assert transform_job.run_job(backfill)["rows_written"] == 1
