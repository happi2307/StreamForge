# ADR 006: One sales contract for every stage

## Status

Accepted.

## Context

The validator, the Glue transform and the Aurora loader each had their own rule
for `sales`. The validator accepted any number, Glue accepted whole numbers
only, and the loader also refused negatives. A file of ordinary prices passed
validation, was quarantined in full by Glue, and never reached Athena. The user
saw a successful upload.

## Decision

`shared/sales_rules.py` defines a valid amount, and all three stages import it.
An amount is an exact decimal with at most two decimal places, stored as
`DECIMAL(18, 2)` in Parquet, the Glue catalog and Aurora. Negative amounts are
refunds and are accepted. Amounts finer than a cent are rejected with a reason
instead of being rounded.

The curated dataset moves to a new prefix and table, `customers-v3` and
`customers_curated_v3`, because Athena cannot read the older whole-number
Parquet files through a decimal column.

## Consequences

A row accepted at upload is not dropped later by a different rule. A test runs
the same rows through the logic of all three stages. Changing the rule means
changing one file, but also redeploying three components together. Existing
batches need a one-off backfill, described in the
[loader runbook](../runbooks/phase5-database-loader.md).
