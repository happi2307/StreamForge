# ADR 005: Aurora PostgreSQL Serverless v2 serving layer (Phase 5)

## Status

Accepted.

## Context

Phases 1–3 land curated, partitioned Parquet in S3, queryable through Athena.
Phase 5 needs a relational serving layer so dashboards, applications, and
reporting can query production-ready tables with joins, indexes, transactions,
and sub-second point lookups — access patterns Athena serves poorly. The loader
must be automatic, idempotent, incremental, and transaction-safe, and reuse the
project's existing KMS/SNS/CloudWatch operational controls.

## Decision

- **Engine:** Amazon Aurora PostgreSQL **Serverless v2**. It auto-scales
  capacity (ACUs) to demo-idle levels, is KMS-encrypted, and provides the
  `MERGE`/`INSERT ... ON CONFLICT` upserts, transactions, and constraints the
  spec requires. Provisioned instances were rejected for always-on cost.
- **Networking:** Aurora stays in a private VPC. The loader and portal use the
  IAM-authenticated **RDS Data API**, avoiding recurring interface endpoint costs.
- **Parquet:** DuckDB reads the files listed in each completed batch manifest.
- **Credentials:** the Data API uses the cluster's RDS-managed secret. No
  credentials are placed in code or environment variables.
- **Load pattern:** curated → `staging` → validate → upsert (`ON CONFLICT`) into
  `analytics` → `audit`, all in one transaction. Idempotency keys on the Phase 3
  `phase3_batch_id`; an already-`SUCCESS` batch is skipped.

## Consequences

Introduces VPC networking and an always-available (if idle-scaled) database,
adding cost and operational surface versus pure serverless S3/Athena. In return
the platform gains transactional, indexed, low-latency serving with full audit
and recovery. Reserved loader concurrency of 1 serialises transactions.
Redelivered manifest events skip successful batches. Query-level audit logging
is a documented follow-up.
