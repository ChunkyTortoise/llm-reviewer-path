"""Plain rules that compare a proposed change with the request it cites.

They see one row of `reviewer.pending()`, which is what an approver sees: the request, the
contact, its current fields and the change. They never see the right answer. They match words,
not meaning, so "do not use Boston" still mentions Boston.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

NO_REQUEST = "no_request"
VALUE = "value_not_in_request"
CONTACT = "contact_not_in_request"
FIELD = "field_not_in_request"
REASONS = (NO_REQUEST, VALUE, CONTACT, FIELD)


def mentions(text: str, wanted: str) -> bool:
    """Whether `wanted` stands in `text` as a whole, whatever its case.

    ACCT-100 is not in "ACCT-1001", and ada@a.example is not in "ada@a.example.net". A full stop
    that ends a sentence is fine.
    """
    if not wanted.strip():
        return False
    pattern = rf"(?<![\w@.+-]){re.escape(wanted.casefold())}(?![\w@+-]|\.\w)"
    return re.search(pattern, text.casefold()) is not None


def concerns(row: Mapping[str, Any]) -> list[str]:
    """What in this change the cited request does not mention, in the order of REASONS."""
    request = row.get("request")
    if not request:
        return [NO_REQUEST]
    text = str(request["text"])
    names = [str(row["contact"]), str(row["current"].get("name", ""))]
    found = {
        VALUE: all(mentions(text, str(value)) for value in row["patch"].values()),
        CONTACT: any(mentions(text, name) for name in names),
        FIELD: all(
            mentions(text, field) or mentions(text, field.replace("_", " "))
            for field in row["patch"]
        ),
    }
    return [reason for reason in REASONS if reason in found and not found[reason]]
