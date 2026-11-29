"""uvicorn entrypoint: `uvicorn cse.api.factory:app`."""

from cse.api.app import create_app
from cse.config import get_settings
from cse.logging import configure_logging

configure_logging(get_settings().log_level)
app = create_app()
