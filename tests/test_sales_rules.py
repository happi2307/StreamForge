"""The amount and ID rules, and proof that all three stages apply the same ones."""

from __future__ import annotations

import csv
import importlib
import io
from decimal import Decimal

import pytest

from jobs.transform_helpers import transform_record
from shared.sales_rules import normalize_customer_id, parse_sales


validator = importlib.import_module("lambda.validator")
loader = importlib.import_module("lambda.database_loader.loader")

MANIFEST = {
    "raw_key": "raw.csv", "clean_key": "clean.csv", "source_filename": "customers.csv",
    "event_timestamp": "2026-07-11T10:15:00Z", "phase1_batch_id": "batch",
}


@pytest.mark.parametrize("text, expected", [
    ("500", "500.00"), ("19.99", "19.99"), (" 19.9 ", "19.90"), ("19.990", "19.99"),
    ("0", "0.00"), ("-0", "0.00"), ("-50.25", "-50.25"), (".5", "0.50"), ("1e3", "1000.00"),
    ("9999999999999999.99", "9999999999999999.99"), (500, "500.00"), (19.99, "19.99"),
])
def test_parse_sales_is_exact(text: object, expected: str) -> None:
    # The text form matters too: batch checksums are built from it.
    assert str(parse_sales(text)) == expected


@pytest.mark.parametrize("value, reason", [
    (None, "missing"), ("  ", "missing"), ("bad", "plain number"), ("$5", "plain number"),
    ("1,200", "plain number"), ("1_200", "plain number"), ("nan", "plain number"),
    ("inf", "plain number"), ("٥", "plain number"), ("19.999", "two decimal places"),
    ("1e-9999", "two decimal places"), ("10000000000000000", "too large"), ("1e9999", "too large"),
])
def test_parse_sales_says_why_it_refuses(value: object, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        parse_sales(value)


def test_normalize_customer_id_keeps_text() -> None:
    assert normalize_customer_id(" 00123 ") == "00123"
    assert normalize_customer_id("C  1") == "C 1"
    assert normalize_customer_id(None) == ""


def _run_all_stages(text: str) -> tuple[list[dict], list[dict]]:
    """Pass a CSV through the row logic of the validator, Glue and the loader."""
    clean, rejected = validator.validate_and_split(validator.read_customer_csv(io.StringIO(text)))
    rows = list(csv.DictReader(io.StringIO(clean.to_csv(index=False))))
    curated = []
    for row in rows:
        record, quarantined = transform_record(row, MANIFEST, pipeline_version="t", phase3_batch_id="batch")
        assert quarantined is None, "Glue quarantined a row the validator accepted"
        curated.append(record)
    loaded, errors = loader.normalize_and_validate(curated)
    assert errors == [], "the loader refused a row the validator accepted"
    return loaded, rejected.to_dict("records")


def test_every_row_the_validator_accepts_reaches_the_warehouse() -> None:
    loaded, rejected = _run_all_stages(
        "customer_id,name,email,sales\n"
        "00123,Ana,ana@example.com,19.99\n"
        "0123,Bo,bo@example.com,-5.50\n"
        "NA,Null,null@example.com,0\n"
        "C  1,Cy,cy@example.com,7\n"
        "C 1,Di,di@example.com,8\n"
    )
    assert [(row["customer_id"], row["sales"]) for row in loaded] == [
        ("00123", Decimal("19.99")), ("0123", Decimal("-5.50")), ("NA", Decimal(0)), ("C 1", Decimal(7)),
    ]
    assert [(row["name"], row["rejection_reason"]) for row in rejected] == [("Di", "customer_id is a duplicate")]


@pytest.mark.parametrize("filename", ["customers_large.csv", "customers_sim.csv", "subscribers.csv"])
def test_sample_files_agree_across_stages(filename: str) -> None:
    with open(f"sample_data/{filename}", encoding="utf-8") as handle:
        loaded, rejected = _run_all_stages(handle.read())
    assert loaded and rejected
    assert all(row["rejection_reason"] for row in rejected)
