"""structlog JSON logging with run_id / request_id bound through contextvars."""

from __future__ import annotations

import logging
import sys
import uuid

import structlog


class _LiveStderr:
    """Resolve sys.stderr at write time, so a replaced or closed stream cannot break logging."""

    def write(self, data: str) -> int:
        return sys.stderr.write(data)

    def flush(self) -> None:
        sys.stderr.flush()


def configure_logging(level: str = "INFO") -> None:
    logging.basicConfig(format="%(message)s", stream=sys.stderr, level=level.upper())
    logging.getLogger("httpx").setLevel(logging.WARNING)  # we log requests ourselves
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.getLevelName(level.upper())),
        logger_factory=structlog.PrintLoggerFactory(file=_LiveStderr()),  # type: ignore[arg-type]
        cache_logger_on_first_use=False,
    )


def get_logger(name: str = "cse") -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)


def new_id() -> str:
    return uuid.uuid4().hex[:12]


def bind_run(run_id: int | str) -> None:
    structlog.contextvars.bind_contextvars(run_id=str(run_id))


def bind_request(request_id: str) -> None:
    structlog.contextvars.bind_contextvars(request_id=request_id)


def clear_context() -> None:
    structlog.contextvars.clear_contextvars()
