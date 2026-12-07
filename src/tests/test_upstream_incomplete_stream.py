import io
import json

import proxy
from config_store import ModelConfig


class _NonStreamResponse:
    def __init__(self, payload):
        self.payload = payload
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def read(self):
        return json.dumps(self.payload).encode()

    def close(self):
        self.closed = True


class _Handler(proxy.ProxyHandler):
    def __init__(self, stream=True):
        self._downstream_stream = stream
        self._upstream_rate_limit_warning = lambda message, delay: None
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

    @property
    def text(self):
        return self.wfile.getvalue().decode()


class _Upstream:
    def __init__(self, frames, error=None):
        self.frames = list(frames)
        self.error = error
        self.status = 200
        self.headers = {"content-type": "text/event-stream"}
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def readline(self):
        if self.frames:
            return self.frames.pop(0)
        if self.error:
            raise self.error
        return b""

    def close(self):
        self.closed = True


def _model():
    return ModelConfig(
        name="test-model",
        model_id="test-model",
        base_url="http://upstream.test",
        api_key="key",
        upstream_model="test-model",
        api_format="chat_completions",
        empty_turn_retries=1,
    )


def _frames(terminal):
    frames = [b'data: {"choices":[{"delta":{"content":"I will call a tool next."}}]}\n', b'\n']
    if terminal:
        frames.extend([
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n',
            b'\n',
            b'data: [DONE]\n',
            b'\n',
        ])
    return frames


def _run_codex(monkeypatch, upstream, stream=True):
    handler = _Handler(stream)
    monkeypatch.setattr(proxy, "open_upstream", lambda *args, **kwargs: upstream)
    body = {"model": "test-model", "input": "hello", "stream": stream}
    payload = {"model": "test-model", "stream": stream}
    method = proxy.ProxyHandler.handle_responses_streaming if stream else proxy.ProxyHandler.handle_responses_non_streaming
    method(handler, body, payload, "key", "http://upstream.test", 30, _model())
    return handler


def _run_anthropic(monkeypatch, upstream, stream=True):
    handler = _Handler(stream)
    monkeypatch.setattr(proxy, "open_upstream", lambda *args, **kwargs: upstream)
    body = {"model": "test-model", "messages": [{"role": "user", "content": "hello"}], "stream": stream}
    payload = {"model": "test-model", "stream": stream}
    method = proxy.ProxyHandler.handle_streaming if stream else proxy.ProxyHandler.handle_non_streaming
    method(handler, body, payload, "key", "http://upstream.test", 30, _model())
    return handler


def test_codex_partial_eof_requests_client_retry_instead_of_completing(monkeypatch):
    handler = _run_codex(monkeypatch, _Upstream(_frames(terminal=False)))
    assert "response.failed" in handler.text
    assert "retryable_error" in handler.text
    assert "Please retry the request" in handler.text
    assert "response.completed" not in handler.text


def test_codex_normal_terminal_event_still_completes(monkeypatch):
    handler = _run_codex(monkeypatch, _Upstream(_frames(terminal=True)))
    assert "response.completed" in handler.text
    assert "response.failed" not in handler.text


def test_codex_read_timeout_is_retryable(monkeypatch):
    upstream = _Upstream(_frames(terminal=False), TimeoutError("read timed out"))
    handler = _run_codex(monkeypatch, upstream)
    assert "response.failed" in handler.text
    assert "retryable_error" in handler.text
    assert "Timed out while waiting for upstream SSE data" in handler.text


def test_anthropic_partial_eof_returns_error_event_not_normal_end(monkeypatch):
    handler = _run_anthropic(monkeypatch, _Upstream(_frames(terminal=False)))
    assert "event: error" in handler.text
    assert "overloaded_error" in handler.text
    assert "Please retry the request" in handler.text
    assert "message_stop" not in handler.text


def test_anthropic_partial_eof_recovers_with_non_stream_request(monkeypatch):
    responses = iter([
        _Upstream(_frames(terminal=False)),
        _NonStreamResponse({
            "choices": [{
                "message": {"role": "assistant", "content": "RETRY_SUCCESS"},
                "finish_reason": "stop",
            }],
        }),
    ])
    monkeypatch.setattr(proxy, "open_upstream", lambda *args, **kwargs: next(responses))
    handler = _Handler(stream=True)
    body = {"model": "test-model", "messages": [{"role": "user", "content": "hello"}], "stream": True}
    payload = {"model": "test-model", "stream": True}
    proxy.ProxyHandler.handle_streaming(handler, body, payload, "key", "http://upstream.test", 30, _model())
    assert "RETRY_SUCCESS" in handler.text
    assert "message_stop" in handler.text
    assert "overloaded_error" not in handler.text


def test_anthropic_normal_terminal_event_still_finishes(monkeypatch):
    handler = _run_anthropic(monkeypatch, _Upstream(_frames(terminal=True)))
    assert "message_stop" in handler.text
    assert "overloaded_error" not in handler.text


def test_codex_non_stream_fallback_eof_returns_retryable_json(monkeypatch):
    calls = []

    def fake_open(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return _Upstream(_frames(terminal=False))

    monkeypatch.setattr(proxy, "open_upstream", fake_open)
    handler = _Handler(stream=False)
    body = {"model": "test-model", "input": "hello", "stream": False}
    payload = {"model": "test-model", "stream": False}
    proxy.ProxyHandler.handle_responses_non_streaming(handler, body, payload, "key", "http://upstream.test", 30, _model())
    assert handler.status == 502
    assert "retryable_error" in handler.text
    assert "Please retry the request" in handler.text


def test_anthropic_non_stream_fallback_eof_returns_retryable_json(monkeypatch):
    calls = []

    def fake_open(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return _Upstream(_frames(terminal=False))

    monkeypatch.setattr(proxy, "open_upstream", fake_open)
    handler = _Handler(stream=False)
    body = {"model": "test-model", "messages": [{"role": "user", "content": "hello"}], "stream": False}
    payload = {"model": "test-model", "stream": False}
    proxy.ProxyHandler.handle_non_streaming(handler, body, payload, "key", "http://upstream.test", 30, _model())
    assert handler.status == 529
    assert "overloaded_error" in handler.text
    assert "Please retry the request" in handler.text
