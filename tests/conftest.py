"""Keep tests offline and fail on deprecated harness usage."""

import pytest
from pydantic_ai import models

models.ALLOW_MODEL_REQUESTS = False


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "filterwarnings", "error::pydantic_ai_harness._warn.HarnessDeprecationWarning"
    )
