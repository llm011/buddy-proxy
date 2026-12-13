import asyncio
from types import SimpleNamespace
from unittest.mock import Mock, AsyncMock

import pytest
from fastapi import HTTPException

from buddy_proxy.codebuddy_provider import forward
from buddy_proxy.core import settings, context_guard
from buddy_proxy.core.metrics import MetricsCollector
from buddy_proxy.web.ui import models_api


def test_limits(monkeypatch):
    state = SimpleNamespace(metrics=MetricsCollector(None))
    monkeypatch.setattr(models_api, 'get_state', lambda: state)
    monkeypatch.setattr(forward, 'get_state', lambda: state)
    monkeypatch.setattr(forward, 'diagnostic', Mock())
    save = Mock()
    monkeypatch.setattr(settings, 'save_settings', save)
    request = SimpleNamespace(client=SimpleNamespace(host='127.0.0.1'))
    body = {'model': 'a/b', 'messages': [{'role': 'user', 'content': 'x'*100}]}
    limit = context_guard.estimate_body_tokens(body) - 1
    for value in [False, -1, '1', 1.5, limit, 0]:
        request.json = AsyncMock(return_value={'model': 'A/B', 'limit': value})
        if type(value) is not int or value < 0:
            with pytest.raises(HTTPException):
                asyncio.run(models_api.ui_set_input_limit(request))
            save.assert_not_called()
            continue
        asyncio.run(models_api.ui_set_input_limit(request))
        assert settings.input_limits(save.call_args.args[0]) == state.input_limits
        if value:
            with pytest.raises(forward.ContextWindowExceeded) as exc:
                asyncio.run(forward.forward_chat(body, 'openai'))
            assert exc.value.status_code == 400
            assert state.metrics.query_logs()["rows"][0]["error"] == "input_limit"
    assert asyncio.run(models_api.ui_input_limits(request)) == {'limits': {}}
