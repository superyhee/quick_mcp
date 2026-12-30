from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def total(values: list[float]) -> float:
    """返回所有数字之和。"""
    logger.debug("total of %d values", len(values))
    return float(sum(values))
