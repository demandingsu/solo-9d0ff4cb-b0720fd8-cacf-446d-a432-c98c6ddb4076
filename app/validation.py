from __future__ import annotations

import re

from fastapi import HTTPException, status

VALID_OPTION = re.compile(r"^[A-Z]$")


def normalize_answer(value: str) -> str:
    v = value.strip().upper()
    if not VALID_OPTION.match(v):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"invalid answer {value!r}: expected a single letter A-Z",
        )
    return v
