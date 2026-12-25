# Cost

Measured, not estimated. The figures below are the actual Cost Explorer numbers
for the deployed `dev` environment in `us-east-1`, so they include whatever the
free tier already absorbs.

## Measured — August 2026

Gross usage was **$11.74**. Credits covered all of it, so the net payable was
**$0.00**; the gross figure is the one that matters, because credits run out.

| Service | Cost | Share | Note |
| --- | ---: | ---: | --- |
| AWS WAF | $7.00 | 60% | Web ACL on CloudFront, plus per-rule charges |
| EC2 — Other | $2.74 | 23% | **Not StreamForge** — an unrelated 30 GB gp3 volume in `ap-south-1` |
| KMS | $2.00 | 17% | Two customer-managed keys at $1 each |
| RDS | <$0.01 | — | Historical RDS usage, not current warehouse spend |
| S3 | <$0.01 | — | ~56 KB across seven buckets |
| DynamoDB, API Gateway, Lambda, Glue, Athena, CloudFront, Cognito, SNS, SQS | $0.00 | — | Inside the free tier at this volume |

Attributable to StreamForge: **$9.01/month**.

Two things dominate, and neither is the data pipeline:

- **WAF is 60% of the bill.** A CloudFront web ACL costs $5/month before a
  single request reaches it, plus $1 per rule. It is the only fixed cost of
  meaningful size in the platform.
- **KMS is 17%.** One key per environment at $1/month, plus API requests.

Compute is effectively free at portfolio volume. Lambda, Glue, Athena and
CloudFront all bill $0.00.

## Reproducing these numbers

The Cost Explorer API charges **$0.01 per request**, which is why the portal's
Cost page ships recorded figures rather than polling live:

```bash
aws ce get-cost-and-usage \
  --time-period Start=2026-08-01,End=2026-09-01 \
  --granularity MONTHLY --metrics UnblendedCost \
  --filter '{"Dimensions":{"Key":"RECORD_TYPE","Values":["Usage"]}}' \
  --group-by Type=DIMENSION,Key=SERVICE
```

Filtering on `RECORD_TYPE=Usage` matters: without it, credits net the total to
approximately zero and the report looks free.

## Deployed dev warehouse

The dev cluster uses `serverless_min_acu = 0` with `seconds_until_auto_pause`,
so it can pause when idle. The August snapshot is not a forecast of its cost.

The loader and portal use the **RDS Data API** to reach private Aurora over
IAM. Neither needs paid interface endpoints or a NAT gateway.

Scale-to-zero requires a supported Aurora version. The module defaults to
Aurora PostgreSQL 17.9.

## Controls

- Partitioned Parquet and Athena workgroup byte limits cap analytics spend.
- Lifecycle rules expire quarantine objects after 180 days and Athena results
  after 30.
- Reserved concurrency on the Lambdas bounds runaway invocation cost.
- `terraform destroy` on the dev environment returns the bill to zero.
