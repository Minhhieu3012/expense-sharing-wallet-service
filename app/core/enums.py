from __future__ import annotations

from enum import StrEnum


class SplitType(StrEnum):
    """3 chế độ chia tiền của hệ thống (khớp ràng buộc chk_expenses_split_type)."""

    EQUAL = "EQUAL"
    EXACT = "EXACT"
    PERCENTAGE = "PERCENTAGE"


__all__ = ["SplitType"]
