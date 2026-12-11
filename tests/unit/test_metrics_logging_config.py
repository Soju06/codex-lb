from __future__ import annotations

import logging
import logging.config
from unittest.mock import Mock

import pytest
from starlette.types import Receive, Scope, Send

from app.main import _metrics_server_config

pytestmark = pytest.mark.unit


async def _metrics_app(_scope: Scope, _receive: Receive, _send: Send) -> None:
    pass


def test_metrics_config_preserves_process_logging(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    configure_logging = Mock()
    monkeypatch.setattr(logging.config, "dictConfig", configure_logging)
    caplog.set_level(logging.INFO, logger="uvicorn.access")
    caplog.set_level(logging.DEBUG, logger="uvicorn.error")

    _metrics_server_config(_metrics_app, port=9090)

    configure_logging.assert_not_called()
    assert logging.getLogger("uvicorn.access").level == logging.INFO
    assert logging.getLogger("uvicorn.error").level == logging.DEBUG
