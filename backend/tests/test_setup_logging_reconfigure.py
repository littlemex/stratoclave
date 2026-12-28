"""A second `setup_logging()` must not strand loggers that already cached the
configuration (`cache_logger_on_first_use`): `capture_logs()`, and any later
reconfiguration, would not reach them. Same trap as #355, at its source.
"""
from __future__ import annotations

from structlog.testing import capture_logs

from core.logging import get_logger, setup_logging


def test_a_logger_used_before_reconfiguration_is_still_captured():
    setup_logging(environment="development")
    logger = get_logger("test.reconfigure")
    logger.info("first_use")  # caches the bound logger and its processors

    setup_logging(environment="development")

    with capture_logs() as logs:
        logger.warning("after_reconfigure")
    assert [e["event"] for e in logs] == ["after_reconfigure"]
