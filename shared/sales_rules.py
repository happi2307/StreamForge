"""The one definition of a valid ``sales`` amount and customer ID.

The validator, the Glue transform and the Aurora loader each used to carry
their own rule, so a row accepted by one stage could be dropped by the next.
All three now import this module. It is packaged flat beside each entry point
and uses only the standard library.

An amount is an exact decimal with at most two decimal places. Negative amounts
are valid: they represent refunds. Anything finer than a cent is refused rather
than rounded, so the pipeline never alters money silently.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any


# Matches DECIMAL(18, 2) in the Glue catalog and NUMERIC(18, 2) in Aurora.
SALES_PRECISION = 18
SALES_SCALE = 2
_CENT = Decimal(1).scaleb(-SALES_SCALE)
_MAX_INTEGER_DIGITS = SALES_PRECISION - SALES_SCALE
_NUMBER = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]{1,4})?")


def parse_sales(value: Any) -> Decimal:
    """Return *value* as an exact amount, or raise ``ValueError`` saying why not."""
    text = "" if value is None else str(value).strip()
    if not text:
        raise ValueError("sales is missing")
    if not _NUMBER.fullmatch(text):
        raise ValueError("sales is not a plain number")

    amount = Decimal(text)
    if amount and amount.adjusted() >= _MAX_INTEGER_DIGITS:
        raise ValueError("sales is too large")
    # Compare exponents, not rounded values: rounding is what we refuse to do.
    if amount and amount.normalize().as_tuple().exponent < -SALES_SCALE:
        raise ValueError("sales has more than two decimal places")
    # Adding zero turns "-0" into "0"; the fixed scale keeps checksums stable.
    return amount.quantize(_CENT) + 0


def normalize_customer_id(value: Any) -> str:
    """Return a customer ID as text, with surrounding and repeated spaces removed."""
    return "" if value is None else " ".join(str(value).split())
