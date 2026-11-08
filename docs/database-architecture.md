# Phase 5 — database architecture

The Phase 5 serving layer loads the Phase 3 curated Parquet dataset into an
Amazon Aurora PostgreSQL database so dashboards, applications, and reporting can
query production-ready, indexed, transactional tables. It integrates with the
existing pipeline through a manifest written after Glue commits each batch.

See [ADR 005](adr/005-aurora-serverless-v2-serving-layer.md) for the engine,
networking, and driver decisions, and
[the loader runbook](runbooks/phase5-database-loader.md) for operations.

## Database architecture

```mermaid
flowchart LR
    Curated["Curated Parquet S3"] --> Glue["Phase 3 batch manifest"]
    Glue --> EB["S3 Object Created via EventBridge"]
    EB --> Loader["Database Loader Lambda"]
    Secrets["RDS-managed secret"] --> DataAPI["RDS Data API"]
    Loader --> DataAPI
    DataAPI --> Aurora[("Aurora PostgreSQL Serverless v2")]
    Loader --> SNS["Phase 4 SNS alerts"]
    Loader --> CW["CloudWatch logs / metrics"]
    Aurora --> Serve["Dashboards / Apps / Reporting"]

    subgraph VPC["Private VPC (no NAT)"]
        Aurora
    end
```

### Schemas and tables

| Schema | Table | Purpose |
| --- | --- | --- |
| `staging` | `customers` | Disposable per-batch landing zone (UNLOGGED); mirrors the curated row shape. |
| `analytics` | `customers` | Production customer records. **PK / upsert key: `customer_id`.** |
| `analytics` | `sales` | Per-customer, per-batch sales fact. Unique `(customer_id, batch_id)`; FK to `analytics.customers`. |
| `audit` | `batch_metadata` | One row per batch; source of truth for idempotency. `status ∈ IN_PROGRESS/SUCCESS/FAILED/SKIPPED`. |
| `audit` | `load_errors` | Rejected records captured during a load. |

DDL lives in `database/schema.sql`, `database/indexes.sql`, and
`database/constraints.sql`. Indexes cover the business keys `customer_id`,
`batch_id`, and `processed_timestamp`. Terraform packages these scripts with
the loader and invokes its idempotent bootstrap after Aurora is ready.

Column names mirror the Phase 3 curated dataset produced by
`jobs/transform_helpers.py`; the Phase 3 `phase3_batch_id` is the Phase 5
`batch_id`.

## Loading workflow

```mermaid
flowchart TD
    A["Serving manifest created"] --> M["Read batch manifest + verify checksum"]
    M --> B["Read listed Parquet objects (DuckDB)"]
    B --> C{"Batch already SUCCESS?"}
    C -- yes --> Skip["Log SKIPPED · stop"]
    C -- no --> D["Normalize + validate rows"]
    D --> E["BEGIN transaction"]
    E --> F["Load staging.customers"]
    F --> G["Pre-merge validation"]
    G --> H["Upsert analytics.customers + analytics.sales"]
    H --> I["Post-merge validation"]
    I --> J["Record load_errors (if any)"]
    J --> K["Finalize audit.batch_metadata = SUCCESS"]
    K --> L["COMMIT · structured log"]
```

Never load directly into production: curated → staging → validate → MERGE →
production. The upsert uses `INSERT ... ON CONFLICT (customer_id) DO UPDATE`
(the portable PostgreSQL MERGE idiom; `sql/merge.sql` also documents the
SQL:2003 `MERGE`). Reserved loader concurrency of 1 serialises transactions;
redelivered manifest events skip batches already marked `SUCCESS`.

## Transaction flow

```mermaid
flowchart TD
    Begin["BEGIN"] --> Steps["stage · validate · merge · audit"]
    Steps --> Ok{"All critical steps OK?"}
    Ok -- yes --> Commit["COMMIT (atomic load)"]
    Ok -- no --> Rollback["ROLLBACK"]
    Rollback --> Mark["Mark batch FAILED (own txn)"]
    Mark --> Notify["Publish SNS alert · raise"]
```

The whole batch is one transaction — **no partial loads**. A critical failure
rolls the batch back; the batch is then marked `FAILED` in a separate committed
transaction and an SNS alert is published. Individual bad *records* do not fail
the batch: they are written to `audit.load_errors` and processing continues.

## Audit workflow

```mermaid
flowchart LR
    Start["begin_batch → IN_PROGRESS"] --> Load["load + validate"]
    Load --> Errs["record_errors → audit.load_errors"]
    Load --> Final["finalize_batch → SUCCESS\n(records_loaded/updated/failed,\nduration_ms, checksum)"]
    Load -->|failure| Fail["mark_failed → FAILED"]
```

`audit.batch_metadata` records `records_loaded`, `records_updated`,
`records_failed`, `duration_ms`, `status`, and a content `checksum` per batch.
Operational queries are in `sql/audit_queries.sql`.

## Retry / recovery flow

```mermaid
flowchart TD
    Fail["Batch FAILED / undeliverable"] --> EB["EventBridge retries (bounded)"]
    EB -->|exhausted| DLQ["Loader SQS DLQ"]
    DLQ --> Ops["Operator inspects + replays"]
    Ops --> Replay["Re-emit curated event"]
    Replay --> Idem{"Batch already SUCCESS?"}
    Idem -- yes --> NoOp["Skip (idempotent)"]
    Idem -- no --> Reload["Reload batch"]
```

EventBridge retries failed deliveries a bounded number of times before parking
the event in the loader DLQ for investigation and replay. Because loads are
idempotent by `batch_id`, replaying is always safe.

## Validation

**Pre-merge** (against staging): row count > 0, mandatory fields present,
non-negative numeric sales, no duplicate business keys.
**Post-merge**: source row count equals destination row count for the batch,
staged total sales equals loaded total sales, and no duplicate customers in
production. Any failed invariant aborts the transaction. Queries are in
`sql/validation.sql`.

## Security

- Aurora and its RDS-managed secret are KMS-encrypted. Aurora stays private;
  the loader uses the Data API instead of a PostgreSQL port.
- IAM scopes the loader to the cluster, its secret, curated files and serving
  manifests, the alert topic, and the dead-letter queue.

## Performance tuning

- The Data API groups staging inserts into parameterized batches.
- Batch upserts run as set-based `INSERT ... SELECT ... ON CONFLICT` statements.
- Indexes cover `customer_id`, `batch_id`, and `processed_timestamp`.
- `staging.customers` is UNLOGGED for load throughput.
- Aurora Serverless v2 scales ACUs between the configured min/max under load.

## Monitoring

The `streamforge-dev-phase5-serving` CloudWatch dashboard shows loader
invocations/errors/duration, records loaded vs rejected, Aurora
capacity/connections, and DLQ depth. Alarms (loader errors, duration,
DLQ messages, excessive failed records) publish to the existing Phase 4 SNS
topic.

## Deployment

Terraform publishes both Glue scripts and the Lambda archive. On an existing
installation, review the dev catalog cutover before applying, then follow the
smoke test in the loader runbook.

```powershell
# 1. Build the loader archive (Linux-compatible wheels)
python scripts/package_lambdas.py --environment dev --include-dashboard --include-loader

# 2. Offline Terraform checks
terraform fmt -check -recursive terraform
terraform -chdir=terraform/environments/dev init -backend=false
terraform -chdir=terraform/environments/dev validate

# 3. A reviewed Terraform apply bootstraps the packaged schema automatically.
```
