import io
import json
import threading
import time
import urllib.error
import urllib.request

import pytest

import proxy
import transformer
from config_store import ModelConfig


class _Response:
    def __init__(self, payload=b'{"ok":true}'):
        self.payload = payload
        self.status = 200
        self.headers = {}
        self.closed = False

    def read(self):
        return self.payload

    def close(self):
        self.closed = True


def _model(name, **overrides):
    values = {
        "name": name,
        "model_id": name,
        "base_url": "http://upstream.test",
        "api_key": "key",
        "upstream_model": name,
        "api_format": "chat_completions",
        "upstream_max_concurrency": 1,
        "rate_limit_max_retries": 3,
        "rate_limit_base_delay": 1.0,
        "rate_limit_max_delay": 20.0,
    }
    values.update(overrides)
    return ModelConfig(**values)


def _error(code, body, headers=None):
    return urllib.error.HTTPError(
        "http://upstream.test",
        code,
        "upstream error",
        headers or {},
        io.BytesIO(body),
    )


def test_cooldown_hint_controls_retry_delay_and_notifies_downstream(monkeypatch):
    calls = []
    sleeps = []
    warnings = []
    body = b"No deployments available. Try again in 20 seconds. All deployments are in cooldown."

    def fake_urlopen(request, timeout):
        calls.append(request.full_url)
        if len(calls) <= 2:
            raise _error(429, body)
        return _Response()

    monkeypatch.setattr(transformer.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(transformer.time, "sleep", sleeps.append)
    model = _model("cooldown-model")
    with transformer.open_upstream(
        {"model": model.upstream_model, "stream": False},
        model.api_key,
        model.base_url,
        30,
        model.api_format,
        model_config=model,
        on_rate_limit=lambda message, delay: warnings.append((message, delay)),
    ) as response:
        assert response.read() == b'{"ok":true}'

    assert len(calls) == 3
    assert sleeps == [20.0, 20.0]
    assert warnings == [(body.decode(), 20.0), (body.decode(), 20.0)]


def test_final_rate_limit_error_body_remains_readable_and_lock_is_released(monkeypatch):
    calls = []

    def fake_urlopen(request, timeout):
        calls.append(request.full_url)
        raise _error(429, b'{"error":{"message":"still limited"}}')

    monkeypatch.setattr(transformer.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(transformer.time, "sleep", lambda _: None)
    model = _model("final-error-model", rate_limit_max_retries=1, rate_limit_base_delay=0)
    with pytest.raises(urllib.error.HTTPError) as caught:
        transformer.open_upstream(
            {"model": model.upstream_model},
            model.api_key,
            model.base_url,
            30,
            model.api_format,
            model_config=model,
        )
    assert len(calls) == 2
    assert "still limited" in transformer.upstream_error_message(caught.value)

    monkeypatch.setattr(transformer.urllib.request, "urlopen", lambda *args, **kwargs: _Response())
    with transformer.open_upstream(
        {"model": model.upstream_model},
        model.api_key,
        model.base_url,
        30,
        model.api_format,
        model_config=model,
    ):
        pass


def test_non_rate_limit_errors_are_not_retried(monkeypatch):
    calls = []

    def fake_urlopen(request, timeout):
        calls.append(request.full_url)
        raise _error(500, b"boom")

    monkeypatch.setattr(transformer.urllib.request, "urlopen", fake_urlopen)
    model = _model("server-error-model")
    with pytest.raises(urllib.error.HTTPError):
        transformer.open_upstream(
            {"model": model.upstream_model},
            model.api_key,
            model.base_url,
            30,
            model.api_format,
            model_config=model,
        )
    assert len(calls) == 1


def test_same_model_waits_until_streaming_response_is_closed(monkeypatch):
    calls = []
    second_attempt = threading.Event()
    second_finished = threading.Event()

    def fake_urlopen(request, timeout):
        calls.append(request.full_url)
        return _Response()

    monkeypatch.setattr(transformer.urllib.request, "urlopen", fake_urlopen)
    model = _model("serial-model", rate_limit_max_retries=0)
    first = transformer.open_upstream(
        {"model": model.upstream_model, "stream": True},
        model.api_key,
        model.base_url,
        30,
        model.api_format,
        model_config=model,
    )

    def second_request():
        second_attempt.set()
        with transformer.open_upstream(
            {"model": model.upstream_model, "stream": True},
            model.api_key,
            model.base_url,
            30,
            model.api_format,
            model_config=model,
        ):
            pass
        second_finished.set()

    thread = threading.Thread(target=second_request)
    thread.start()
    assert second_attempt.wait(1)
    time.sleep(0.05)
    assert len(calls) == 1
    assert not second_finished.is_set()
    first.close()
    thread.join(1)
    assert second_finished.is_set()
    assert len(calls) == 2


def test_different_models_do_not_block_each_other(monkeypatch):
    calls = []
    monkeypatch.setattr(
        transformer.urllib.request,
        "urlopen",
        lambda request, timeout: calls.append(request.full_url) or _Response(),
    )
    first_model = _model("parallel-a", rate_limit_max_retries=0)
    second_model = _model("parallel-b", rate_limit_max_retries=0)
    first = transformer.open_upstream(
        {"model": first_model.upstream_model, "stream": True},
        first_model.api_key,
        first_model.base_url,
        30,
        first_model.api_format,
        model_config=first_model,
    )
    second = transformer.open_upstream(
        {"model": second_model.upstream_model, "stream": True},
        second_model.api_key,
        second_model.base_url,
        30,
        second_model.api_format,
        model_config=second_model,
    )
    assert len(calls) == 2
    first.close()
    second.close()


class _WarningHandler:
    def __init__(self, stream):
        self._downstream_stream = stream
        self._sse_headers_sent = False
        self.status = None
        self.response_headers = {}
        self.wfile = io.BytesIO()
        self.close_connection = False

    def send_response(self, status, message=None):
        self.status = status

    def send_header(self, name, value):
        self.response_headers[name] = value

    def end_headers(self):
        pass


def test_streaming_warning_is_nonterminal_sse_comment_and_headers_are_not_repeated():
    handler = _WarningHandler(stream=True)
    proxy.ProxyHandler._upstream_rate_limit_warning(handler, "Try again in 20 seconds", 20.0)
    assert handler.status == 200
    payload = handler.wfile.getvalue().decode()
    assert payload.startswith(": upstream rate limited: Try again in 20 seconds")
    assert "retrying in 20.00s" in payload
    assert handler.response_headers["warning"].startswith("299 SHTUCodeProxy")

    proxy.send_sse_headers(handler)
    assert handler.status == 200


def test_non_streaming_warning_uses_http_warning_header_without_changing_json():
    handler = _WarningHandler(stream=False)
    proxy.ProxyHandler._upstream_rate_limit_warning(handler, "limited", 2.0)
    proxy.send_json(handler, 200, {"ok": True})
    assert handler.response_headers["warning"].startswith("299 SHTUCodeProxy")
    assert json.loads(handler.wfile.getvalue()) == {"ok": True}


def test_rate_limit_config_round_trip_and_clamping():
    model = ModelConfig.from_dict({
        "name": "configured",
        "upstream_max_concurrency": 2,
        "rate_limit_max_retries": 99,
        "rate_limit_base_delay": "0.25",
        "rate_limit_max_delay": "8",
    })
    assert model.upstream_max_concurrency == 2
    assert model.rate_limit_max_retries == 10
    assert model.rate_limit_base_delay == 0.25
    assert model.rate_limit_max_delay == 8.0
    restored = ModelConfig.from_dict(model.to_dict())
    assert restored.upstream_max_concurrency == 2
    assert restored.rate_limit_max_retries == 10


def test_request_state_reset_clears_stale_warning_and_sse_headers():
    handler = _WarningHandler(stream=True)
    handler._upstream_warning_header = '299 SHTUCodeProxy "stale"'
    handler._sse_headers_sent = True
    proxy.ProxyHandler._reset_downstream_request_state(handler)
    assert handler._upstream_warning_header is None
    assert handler._sse_headers_sent is False
    assert handler._downstream_stream is False
