# Phase 5 database loader failures

## Trigger

One of the Phase 5 alarms enters `ALARM`:

- `streamforge-dev-phase5-loader-errors` — the loader Lambda raised an error.
- `streamforge-dev-phase5-loader-duration` — a load exceeded its time budget.
- `streamforge-dev-phase5-loader-dlq-messages` — an event reached the DLQ.
- `streamforge-dev-phase5-failed-records` — too many per-record rejections.

## Investigate

1. Open the `streamforge-dev-phase5-serving` CloudWatch dashboard and identify
   the affected window (invocations, errors, duration, Aurora capacity/connections).
2. Read the structured JSON logs in `/aws/lambda/streamforge-database-loader`.
   Filter by `batch_id`; each line carries `status`, `records_inserted`,
   `records_updated`, `records_failed`, and (on failure) `error`.
3. Query the audit tables (see `sql/audit_queries.sql`):
   - Failed batches: `status = 'FAILED'` in `audit.batch_metadata`.
   - Rejected rows: `audit.load_errors` for the `batch_id`.
4. Check that the Aurora Data API is enabled and the writer can resume from
   auto-pause. The loader retries `DatabaseResumingException` for up to 45 seconds.
5. For permissions errors, check the loader role's Data API permissions on the
   cluster, access to the RDS-managed secret, and KMS permissions.

## Recover

- **Transient failure (Aurora scaling / connection):** invoke the loader with
  the original S3 Object Created event from the DLQ after fixing the cause.
  Transactions prevent partial loads; an already-successful batch is skipped.
- **Data failure (validation):** inspect `audit.load_errors` and upload a
  corrected source file as a new batch. Leave completed manifests and their
  Parquet files intact.
- **Poison event:** if a DLQ message cannot be processed, capture it for
  analysis and delete it once the underlying batch has been reloaded.

## First dev rollout

If the loader is still attached to the old VPC, apply a reviewed loader-only
plan first. Keep its VPC policy and security group until Lambda has released
the old network interfaces, then refresh and apply the remaining plan.

1. Review the dev Terraform plan. Keep the new `customers-v3` S3 prefix and
   `customers_curated_v3` table separate from the old append-only data. The old
   catalog entry is replaced; its S3 objects are retained. Check that Aurora
   and the data buckets are not replaced.
2. After apply, upload a small CSV with a unique name. Wait for the Glue run and
   check that its `serving/batches/` manifest lists only Parquet files.
3. Query the new Athena table by batch ID. In Aurora, compare the accepted rows
   with `analytics.sales` and verify one `SUCCESS` in `audit.batch_metadata`.
4. Re-run Glue and replay the same loader event. The batch must keep the same
   Parquet object count and Aurora sales row count; the loader logs `SKIPPED`.

## Moving to decimal sales

`customers_curated_v3` starts empty. Completed batches keep their markers, so
Glue will not rewrite them unless told to.

1. Deploy the validator, the Glue job and the loader together. Terraform applies
   the Aurora column change through the loader's schema bootstrap. It does not
   update the validator's code, so upload `function.zip` to that Lambda as well.
2. Backfill Athena once:

   ```bash
   aws glue start-job-run --job-name streamforge-transform-customers \
     --arguments '{"--REPROCESS_ALL":"true"}'
   ```

3. Batches that were quarantined in full now load into Aurora. Batches Aurora
   already marked `SUCCESS` are skipped, so decimal rows missing from them stay
   missing. Upload those source files again if Aurora needs the rows.

The backfill reads the existing clean CSVs. IDs that lost leading zeros at
validation are not repaired; upload the original file again for those.

## Escalate

If loads fail across healthy inputs, or Aurora is unavailable, pause further
curated writes, and open an incident with the affected `batch_id`s, log lines,
and the `audit.batch_metadata` rows. Aurora point-in-time recovery covers the
backup retention window if data corruption is suspected.
