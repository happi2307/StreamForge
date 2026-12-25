"""Transactional staging, merge and audit SQL over the Aurora Data API."""

from __future__ import annotations

import contextlib
import os
import time
from decimal import Decimal
from itertools import batched
from typing import Any, Iterator, Mapping, Sequence

from botocore.exceptions import ClientError

if __package__:
    from scripts.bootstrap_schema import split_statements
else:
    from bootstrap_schema import split_statements


def _parameter(name: str, value: Any) -> dict[str, Any]:
    if value is None:
        return {"name": name, "value": {"isNull": True}}
    if isinstance(value, Decimal):
        # The Data API has no decimal field; a hinted string keeps it exact.
        return {"name": name, "value": {"stringValue": str(value)}, "typeHint": "DECIMAL"}
    if isinstance(value, int):
        return {"name": name, "value": {"longValue": value}}
    return {"name": name, "value": {"stringValue": value}}


def _parameters(values: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [_parameter(name, value) for name, value in values.items()]


class Database:
    def __init__(self, client: Any) -> None:
        self._client = client
        self._target = {
            "resourceArn": os.environ["DB_CLUSTER_ARN"],
            "secretArn": os.environ["DB_SECRET_NAME"],
        }
        self._database = os.environ.get("DB_NAME", "streamforge")
        self._transaction_id: str | None = None

    @staticmethod
    def _call(operation: Any, **kwargs: Any) -> dict[str, Any]:
        # Aurora cancels the first request when it wakes from auto-pause.
        deadline = time.monotonic() + 45
        while True:
            try:
                return operation(**kwargs)
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "DatabaseResumingException" or time.monotonic() >= deadline:
                    raise
                time.sleep(3)

    def _run(self, sql: str, **values: Any) -> list[list[Any]]:
        kwargs = {"transactionId": self._transaction_id} if self._transaction_id else {}
        response = self._call(
            self._client.execute_statement, **self._target, database=self._database,
            sql=sql, parameters=_parameters(values), **kwargs,
        )
        return [
            [None if field.get("isNull") else next(iter(field.values())) for field in row]
            for row in response.get("records", [])
        ]

    # -- transaction management ---------------------------------------------
    @contextlib.contextmanager
    def transaction(self) -> Iterator[None]:
        """Run a block inside one transaction; commit on success, else rollback."""
        self._transaction_id = self._call(
            self._client.begin_transaction, **self._target, database=self._database
        )["transactionId"]
        args = {**self._target, "transactionId": self._transaction_id}
        try:
            yield
            self._client.commit_transaction(**args)
        except Exception:
            with contextlib.suppress(Exception):
                self._client.rollback_transaction(**args)
            raise
        finally:
            self._transaction_id = None

    def apply_schema(self, scripts: Sequence[str]) -> None:
        """Apply the packaged idempotent schema scripts atomically."""
        with self.transaction():
            for script in scripts:
                for statement in split_statements(script):
                    self._run(statement)

    # -- idempotency --------------------------------------------------------
    def get_batch_status(self, batch_id: str) -> str | None:
        rows = self._run(
            "SELECT status FROM audit.batch_metadata WHERE batch_id = :b",
            b=batch_id,
        )
        return rows[0][0] if rows else None

    def begin_batch(self, batch_id: str, *, source_file: str, start_time: str) -> None:
        self._run(
            """
            INSERT INTO audit.batch_metadata (batch_id, source_file, start_time, status)
            VALUES (:b, :f, CAST(:t AS timestamptz), 'IN_PROGRESS')
            ON CONFLICT (batch_id) DO UPDATE
            SET source_file = EXCLUDED.source_file,
                start_time  = EXCLUDED.start_time,
                status      = 'IN_PROGRESS'
            """,
            b=batch_id,
            f=source_file,
            t=start_time,
        )

    # -- staging ------------------------------------------------------------
    def reset_staging(self, batch_id: str) -> None:
        self._run(
            "DELETE FROM staging.customers WHERE batch_id = :b", b=batch_id
        )

    def load_staging(self, rows: Sequence[Mapping[str, Any]]) -> int:
        for chunk in batched(rows, 100):
            self._client.batch_execute_statement(
                **self._target, database=self._database, transactionId=self._transaction_id,
                parameterSets=[_parameters({key: row.get(key) for key in _STAGING_KEYS}) for row in chunk],
                sql="""
                INSERT INTO staging.customers (
                    customer_id, name, email, sales, sales_category,
                    ingestion_timestamp, processed_timestamp, phase1_batch_id,
                    batch_id, source_filename, source_raw_key, source_clean_key,
                    pipeline_version
                ) VALUES (
                    :customer_id, :name, :email, :sales, :sales_category,
                    :ingestion_timestamp, :processed_timestamp, :phase1_batch_id,
                    :batch_id, :source_filename, :source_raw_key, :source_clean_key,
                    :pipeline_version
                )
                """,
            )
        return len(rows)

    # -- validation ---------------------------------------------------------
    def validate_pre_merge(self, batch_id: str, *, expected_rows: int) -> None:
        staged = self._run(
            "SELECT count(*) FROM staging.customers WHERE batch_id = :b", b=batch_id
        )[0][0]
        if staged != expected_rows:
            raise ValueError(
                f"pre-merge staged rows {staged} != expected {expected_rows}"
            )

        bad = self._run(
            """
            SELECT
                count(*) FILTER (WHERE customer_id IS NULL OR customer_id = ''),
                count(*) FILTER (WHERE sales IS NULL)
            FROM staging.customers WHERE batch_id = :b
            """,
            b=batch_id,
        )[0]
        if bad[0] or bad[1]:
            raise ValueError(
                f"pre-merge validation failed: missing_key={bad[0]} bad_sales={bad[1]}"
            )

        dupes = self._run(
            """
            SELECT count(*) FROM (
                SELECT customer_id FROM staging.customers
                WHERE batch_id = :b GROUP BY customer_id HAVING count(*) > 1
            ) d
            """,
            b=batch_id,
        )[0][0]
        if dupes:
            raise ValueError(f"pre-merge validation failed: {dupes} duplicate keys")

    def validate_post_merge(self, batch_id: str, *, expected_rows: int) -> None:
        staged_total = self._run(
            "SELECT coalesce(sum(sales), 0) FROM staging.customers WHERE batch_id = :b",
            b=batch_id,
        )[0][0]
        loaded = self._run(
            "SELECT count(*), coalesce(sum(sales_amount), 0) "
            "FROM analytics.sales WHERE batch_id = :b",
            b=batch_id,
        )[0]
        if loaded[0] != expected_rows:
            raise ValueError(
                f"post-merge loaded rows {loaded[0]} != expected {expected_rows}"
            )
        # The Data API returns NUMERIC as text, so compare the amounts themselves.
        if Decimal(loaded[1]) != Decimal(staged_total):
            raise ValueError(
                f"post-merge total sales {loaded[1]} != staged {staged_total}"
            )

    # -- merge --------------------------------------------------------------
    def merge(self, batch_id: str) -> dict[str, int]:
        """Upsert staging into production; return inserted/updated counts."""
        updated = self._run(
            """
            SELECT count(*)
            FROM analytics.customers c
            JOIN staging.customers s ON c.customer_id = s.customer_id
            WHERE s.batch_id = :b
            """,
            b=batch_id,
        )[0][0]

        self._run(_UPSERT_CUSTOMERS_SQL, b=batch_id)
        self._run(_UPSERT_SALES_SQL, b=batch_id)

        total = self._run(
            "SELECT count(DISTINCT customer_id) FROM staging.customers "
            "WHERE batch_id = :b",
            b=batch_id,
        )[0][0]
        return {"inserted": total - updated, "updated": updated}

    # -- audit --------------------------------------------------------------
    def record_errors(self, batch_id: str, errors: Sequence[Mapping[str, str]]) -> None:
        for error in errors:
            self._run(
                """
                INSERT INTO audit.load_errors
                    (batch_id, customer_id, error_message, source_file)
                VALUES (:b, :c, :m, :f)
                """,
                b=batch_id,
                c=error.get("customer_id") or None,
                m=error["error_message"],
                f=error.get("source_file"),
            )

    def finalize_batch(
        self,
        batch_id: str,
        *,
        status: str,
        records_loaded: int,
        records_updated: int,
        records_failed: int,
        checksum: str,
        end_time: str,
    ) -> None:
        self._run(
            """
            UPDATE audit.batch_metadata
            SET status              = :status,
                records_loaded      = :loaded,
                records_updated     = :updated,
                records_failed      = :failed,
                checksum            = :checksum,
                end_time            = CAST(:end AS timestamptz),
                processed_timestamp = CAST(:end AS timestamptz),
                duration_ms         = round(
                    extract(epoch FROM (CAST(:end AS timestamptz) - start_time)) * 1000
                )
            WHERE batch_id = :b
            """,
            status=status,
            loaded=records_loaded,
            updated=records_updated,
            failed=records_failed,
            checksum=checksum,
            end=end_time,
            b=batch_id,
        )

    def mark_failed(self, batch_id: str, *, source_file: str, error_message: str) -> None:
        """Record a batch failure in its own committed transaction."""
        with self.transaction():
            self._run(
                """
                INSERT INTO audit.batch_metadata (batch_id, source_file, status, end_time)
                VALUES (:b, :f, 'FAILED', now())
                ON CONFLICT (batch_id) DO UPDATE
                SET status = 'FAILED', end_time = now()
                """,
                b=batch_id,
                f=source_file,
            )
            self._run(
                """
                INSERT INTO audit.load_errors
                    (batch_id, customer_id, error_message, source_file)
                VALUES (:b, NULL, :m, :f)
                """,
                b=batch_id,
                m=error_message,
                f=source_file,
            )


_STAGING_KEYS = (
    "customer_id",
    "name",
    "email",
    "sales",
    "sales_category",
    "ingestion_timestamp",
    "processed_timestamp",
    "phase1_batch_id",
    "batch_id",
    "source_filename",
    "source_raw_key",
    "source_clean_key",
    "pipeline_version",
)

_UPSERT_CUSTOMERS_SQL = """
INSERT INTO analytics.customers AS c (
    customer_id, name, email, sales, sales_category,
    batch_id, processed_timestamp, source_filename, pipeline_version, updated_at
)
SELECT s.customer_id, s.name, s.email, s.sales, s.sales_category,
       s.batch_id, nullif(s.processed_timestamp, '')::timestamptz,
       s.source_filename, s.pipeline_version, now()
FROM staging.customers s
WHERE s.batch_id = :b
ON CONFLICT (customer_id) DO UPDATE
SET name = EXCLUDED.name, email = EXCLUDED.email, sales = EXCLUDED.sales,
    sales_category = EXCLUDED.sales_category, batch_id = EXCLUDED.batch_id,
    processed_timestamp = EXCLUDED.processed_timestamp,
    source_filename = EXCLUDED.source_filename,
    pipeline_version = EXCLUDED.pipeline_version, updated_at = now()
"""

_UPSERT_SALES_SQL = """
INSERT INTO analytics.sales AS f (
    customer_id, sales_amount, sales_category,
    batch_id, source_filename, ingestion_date, processed_timestamp
)
SELECT s.customer_id, s.sales, s.sales_category, s.batch_id, s.source_filename,
       nullif(s.ingestion_timestamp, '')::timestamptz::date,
       nullif(s.processed_timestamp, '')::timestamptz
FROM staging.customers s
WHERE s.batch_id = :b
ON CONFLICT (customer_id, batch_id) DO UPDATE
SET sales_amount = EXCLUDED.sales_amount, sales_category = EXCLUDED.sales_category,
    source_filename = EXCLUDED.source_filename, ingestion_date = EXCLUDED.ingestion_date,
    processed_timestamp = EXCLUDED.processed_timestamp, loaded_at = now()
"""
