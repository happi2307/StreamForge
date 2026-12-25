"""Validation and cleaning primitives for customer CSV records."""

from __future__ import annotations

import re
from collections import Counter

import pandas as pd

try:  # Flat in the Lambda package, a package import in the repository.
    from sales_rules import normalize_customer_id, parse_sales
except ImportError:
    from shared.sales_rules import normalize_customer_id, parse_sales


REQUIRED_COLUMNS = ("customer_id", "name", "email", "sales")
REASON_COLUMN = "rejection_reason"
REASON_SEPARATOR = "; "
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def is_valid_email(value: object) -> bool:
    """Return whether *value* resembles a valid email address."""
    return isinstance(value, str) and bool(EMAIL_PATTERN.fullmatch(value.strip()))


def _blank(value: object) -> bool:
    return bool(pd.isna(value)) or not str(value).strip()


def _field_problems(customer_id: object, name: object, email: object, sales: object) -> list[str]:
    """Return every problem with one row, ignoring duplicates."""
    problems = []
    if _blank(customer_id):
        problems.append("customer_id is missing")
    if _blank(name):
        problems.append("name is missing")
    if _blank(email):
        problems.append("email is missing")
    elif not is_valid_email(email):
        problems.append("email is not valid")
    try:
        parse_sales(None if pd.isna(sales) else sales)
    except ValueError as exc:
        problems.append(str(exc))
    return problems


def validate_and_split(data: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Split customer rows into clean and rejected dataframes.

    The first valid row for a customer ID is kept and later ones are rejected.
    A row that fails another rule does not reserve its ID, so a corrected row
    further down the file is still accepted. Rejected rows carry every reason
    in ``rejection_reason``.
    """
    # Ensure both sides are sets of plain strings to avoid typing issues
    missing_columns = set(REQUIRED_COLUMNS) - set(map(str, data.columns))
    if missing_columns:
        names = ", ".join(sorted(missing_columns))
        raise ValueError(f"Missing required columns: {names}")

    frame = data.loc[:, REQUIRED_COLUMNS].copy()
    accepted_ids: set[str] = set()
    reasons: list[str] = []
    for row in frame.itertuples(index=False, name=None):
        problems = _field_problems(*row)
        if not problems:
            customer_id = normalize_customer_id(row[0])
            if customer_id in accepted_ids:
                problems.append("customer_id is a duplicate")
            accepted_ids.add(customer_id)
        reasons.append(REASON_SEPARATOR.join(problems))

    frame[REASON_COLUMN] = pd.Series(reasons, index=frame.index, dtype=object)
    valid = frame[REASON_COLUMN] == ""
    clean = frame.loc[valid, list(REQUIRED_COLUMNS)].copy()
    return clean, frame.loc[~valid].copy()


def count_rejection_reasons(rejected: pd.DataFrame) -> dict[str, int]:
    """Count rows per reason, most common first. A row may have several reasons."""
    counts = Counter(
        reason
        for reasons in rejected[REASON_COLUMN]
        for reason in reasons.split(REASON_SEPARATOR)
    )
    return dict(counts.most_common())


def read_customer_csv(source: object) -> pd.DataFrame:
    """Read a customer CSV with every value kept as the text in the file.

    Type inference would turn ID ``00123`` into ``123``, turn ``101`` into
    ``101.0`` when another row's ID is blank, and read a customer named "NA"
    as missing.
    """
    return pd.read_csv(source, dtype=str, keep_default_na=False)
