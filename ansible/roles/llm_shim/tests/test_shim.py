#!/usr/bin/env python3
"""Offline unit tests for the llm_shim translation app.

No live upstream and no sockets: the pure helpers are exercised directly and
the FastAPI endpoints are driven through httpx MockTransport (fake upstream)
plus starlette TestClient. Run from the role root:

    pytest tests/

The card's acceptance map: auth 401 / constant-time path, model rewrite,
schema folding + fence-strip + balanced extraction + Draft202012 validation,
repair-retry then 502, byte-level passthrough incl. stream=true and upstream
error propagation, and the timeout contract.
"""

import asyncio
import importlib.util
import json
import os
import pathlib
import unittest

try:
    import httpx
    from starlette.testclient import TestClient

    WEB_TEST_DEPS = True
except ImportError:  # card's minimal env has only pytest+jsonschema
    httpx = None
    TestClient = None
    WEB_TEST_DEPS = False

from jsonschema import Draft202012Validator

HERE = pathlib.Path(__file__).resolve().parent
MODULE_PATH = HERE.parent / "files" / "shim.py"


def load_shim(env=None):
    """Import shim.py fresh with the given env applied before import.

    The env is left in os.environ (the pytest process is disposable) so a
    later refresh_env() inside the app sees the same values.
    """
    if env:
        os.environ.update(env)
    spec = importlib.util.spec_from_file_location("llm_shim_under_test", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


DEFAULT_TEST_ENV = {
    "SHIM_UPSTREAM_BASE_URL": "http://upstream.invalid:9/v1",
    "SHIM_UPSTREAM_API_KEY": "upstream-key-value",
    "SHIM_API_KEY": "shim-key-value",
    "SHIM_UPSTREAM_MODEL": "Canonical-Model-9",
    "SHIM_TIMEOUT_SECONDS": "900",
    "SHIM_MAX_JSON_RETRIES": "2",
    "SHIM_PORT": "4000",
}

DERIVER_SCHEMA = {
    "type": "object",
    "properties": {
        "observations": {
            "type": "array",
            "items": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
        }
    },
    "required": ["observations"],
}


def openai_body(content):
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": "whatever",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
    }


class HelperTests(unittest.TestCase):
    """Pure-function tests: no FastAPI, no event loop, no sockets."""

    @classmethod
    def setUpClass(cls):
        cls.shim = load_shim(DEFAULT_TEST_ENV)

    def test_build_system_prompt_appends_new_system(self):
        messages = [{"role": "user", "content": "hi"}]
        out = self.shim.build_system_prompt(messages, {"type": "json_object"})
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0], {"role": "user", "content": "hi"})
        self.assertEqual(out[1]["role"], "system")
        self.assertIn("JSON object", out[1]["content"])
        # input not mutated
        self.assertEqual(len(messages), 1)

    def test_build_system_prompt_merges_into_existing_last_system(self):
        messages = [
            {"role": "system", "content": "You are a deriver."},
            {"role": "user", "content": "hi"},
            {"role": "system", "content": "Extra context."},
        ]
        out = self.shim.build_system_prompt(
            messages, {"type": "json_schema", "json_schema": {"name": "obs", "schema": DERIVER_SCHEMA}}
        )
        self.assertEqual(len(out), 3)
        self.assertTrue(out[2]["content"].startswith("Extra context."))
        self.assertIn("JSON Schema", out[2]["content"])
        # the schema itself is embedded
        self.assertIn('"required"', out[2]["content"])

    def test_build_system_prompt_passthrough_for_text_type(self):
        messages = [{"role": "user", "content": "hi"}]
        out = self.shim.build_system_prompt(messages, {"type": "text"})
        self.assertEqual(out, messages)
        self.assertIsNot(out, messages)

    def test_extract_json_clean(self):
        self.assertEqual(self.shim.extract_json('{"a": 1}'), {"a": 1})

    def test_extract_json_fenced(self):
        content = "Sure!\n```json\n{\"a\": 1, \"nested\": {\"b\": [1, 2]}}\n```\nDone."
        self.assertEqual(self.shim.extract_json(content), {"a": 1, "nested": {"b": [1, 2]}})

    def test_extract_json_fenced_no_lang(self):
        content = "```\n{\"a\": 1}\n```"
        self.assertEqual(self.shim.extract_json(content), {"a": 1})

    def test_extract_json_prose_wrapped(self):
        content = 'Here you go: {"note": "with {brace} and \\"quote\\" inside"} hope that helps'
        self.assertEqual(self.shim.extract_json(content), {"note": "with {brace} and \"quote\" inside"})

    def test_extract_json_prose_then_fence(self):
        content = 'I think {oops this is prose\n```json\n{"a": 2}\n```'
        self.assertEqual(self.shim.extract_json(content), {"a": 2})

    def test_extract_json_none_cases(self):
        for bad in (None, 123, "", "no json at all", "{unbalanced", "[1, 2]"):
            self.assertIsNone(self.shim.extract_json(bad), msg=repr(bad))

    def test_validate_json_object_mode(self):
        ok, err = self.shim.validate_json({"a": 1}, None)
        self.assertTrue(ok)
        self.assertIsNone(err)
        ok, err = self.shim.validate_json(None, None)
        self.assertFalse(ok)
        self.assertIn("no JSON object", err)

    def test_validate_json_schema_mode(self):
        good = {"observations": [{"text": "x"}]}
        ok, err = self.shim.validate_json(good, DERIVER_SCHEMA)
        self.assertTrue(ok, msg=err)
        # ground truth: jsonschema itself agrees
        Draft202012Validator(DERIVER_SCHEMA).validate(good)

        bad = {"observations": [{"nope": 1}]}
        ok, err = self.shim.validate_json(bad, DERIVER_SCHEMA)
        self.assertFalse(ok)
        self.assertIn("observations", err)
        self.assertIn("required", err)

        wrong_root = [1, 2]
        ok, err = self.shim.validate_json(wrong_root, DERIVER_SCHEMA)
        self.assertFalse(ok)

    def test_validate_json_broken_schema_reports_not_raises(self):
        ok, err = self.shim.validate_json({"a": 1}, {"type": "nonexistent-type"})
        self.assertFalse(ok)
        self.assertIn("schema is invalid", err)

    def test_repair_instruction_includes_context(self):
        text = self.shim.repair_instruction('{"partial": ', "$.observations: is required")
        self.assertIn('{"partial": ', text)
        self.assertIn("$.observations: is required", text)

    def test_check_bearer_value(self):
        check = self.shim.check_bearer_value
        self.assertTrue(check("Bearer shim-key-value", "shim-key-value"))
        self.assertTrue(check("bearer shim-key-value", "shim-key-value"))  # scheme case-insensitive
        self.assertFalse(check("Bearer wrong", "shim-key-value"))
        self.assertFalse(check("Token shim-key-value", "shim-key-value"))
        self.assertFalse(check(None, "shim-key-value"))
        self.assertFalse(check("", "shim-key-value"))
        # fails closed with no configured key (mis-deploy must not run open)
        self.assertFalse(check("Bearer shim-key-value", ""))


class EndpointTests(unittest.TestCase):
    """Full-app tests with the upstream faked at the transport layer.

    Skipped in the card's minimal pytest+jsonschema environment; runs under
    the role image's full dependency set.
    """

    @classmethod
    def setUpClass(cls):
        if not WEB_TEST_DEPS:
            raise unittest.SkipTest("endpoint tests need httpx + starlette testclient")
        cls.shim = load_shim(DEFAULT_TEST_ENV)

    def drive_app(self, handler_request, transport_handler):
        """Install a MockTransport-backed client on the app and run a request.

        Returns (response, captured_upstream_requests).
        """
        calls = []

        def spy(request):
            calls.append(request)
            return transport_handler(request)

        self.shim.refresh_env()
        self.shim.HTTP_CLIENT = httpx.AsyncClient(
            transport=httpx.MockTransport(spy),
            timeout=self.shim._default_timeout(),
            headers=self.shim._upstream_headers(),
        )
        with TestClient(self.shim.app) as client:  # lifespan: our client survives
            response = client.request(
                handler_request["method"],
                handler_request["url"],
                headers=handler_request.get("headers"),
                json=handler_request.get("json"),
                content=handler_request.get("content"),
            )
        return response, calls

    def auth(self):
        return {"authorization": "Bearer shim-key-value"}

    # -- endpoints ---------------------------------------------------------

    def test_health_open_no_auth(self):
        response, calls = self.drive_app({"method": "GET", "url": "/health"}, lambda r: httpx.Response(200))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")
        self.assertEqual(calls, [])  # never touches upstream

    def test_chat_requires_auth(self):
        req = {"method": "POST", "url": "/v1/chat/completions", "json": {"model": "x", "messages": []}}
        for headers in (None, {"authorization": "***"}, {"authorization": "shim-key-value"}, {}):
            response, calls = self.drive_app(
                dict(req, headers=headers),
                lambda r: self.fail("upstream must not be called when auth fails"),
            )
            self.assertEqual(response.status_code, 401, msg=repr(headers))
            self.assertIn("error", response.json())
            self.assertEqual(response.json()["error"]["type"], "invalid_request_error")
            self.assertEqual(calls, [])

    def test_models_requires_auth_and_passes_through(self):
        payload = json.dumps({"object": "list", "data": [{"id": "Canonical-Model-9"}]})
        response, calls = self.drive_app(
            {"method": "GET", "url": "/v1/models"},
            lambda r: httpx.Response(200, content=payload, headers={"content-type": "application/json"}),
        )
        # unauthenticated -> 401, upstream untouched
        self.assertEqual(response.status_code, 401)
        self.assertEqual(calls, [])
        response, calls = self.drive_app(
            {"method": "GET", "url": "/v1/models", "headers": self.auth()},
            lambda r: httpx.Response(200, content=payload, headers={"content-type": "application/json"}),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, payload.encode())
        self.assertEqual(str(calls[0].url), "http://upstream.invalid:9/v1/models")
        self.assertIn("Bearer upstream-key-value", calls[0].headers["authorization"])

    # -- plain passthrough --------------------------------------------------

    def test_plain_chat_model_rewrite_and_byte_response(self):
        body = {"model": "client-alias", "messages": [{"role": "user", "content": "hi"}], "temperature": 0.7}
        outbound = json.dumps(openai_body("hello there"), sort_keys=True).encode()
        response, calls = self.drive_app(
            {"method": "POST", "url": "/v1/chat/completions", "headers": self.auth(), "json": body},
            lambda r: httpx.Response(200, content=outbound, headers={"content-type": "application/json", "x-upstream": "yes"}),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, outbound)  # byte-identical
        self.assertEqual(response.headers["x-upstream"], "yes")  # custom header preserved
        sent = json.loads(calls[0].content)
        self.assertEqual(sent["model"], "Canonical-Model-9")  # unconditional rewrite
        self.assertEqual(sent["temperature"], 0.7)  # other params survive
        self.assertNotIn("response_format", sent)
        # client auth never leaks to upstream; upstream key is used instead
        self.assertIn("Bearer upstream-key-value", calls[0].headers["authorization"])

    def test_upstream_error_propagates_status_and_body(self):
        err_body = b'{"error":{"message":"bad thing","type":"server_error"}}'

        class ErrStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield err_body

        response, calls = self.drive_app(
            {
                "method": "POST",
                "url": "/v1/chat/completions",
                "headers": self.auth(),
                "json": {"model": "m", "messages": []},
            },
            # stream= (not content=) mirrors a real network response: the
            # passthrough branch iterates aiter_raw on an unconsumed stream.
            lambda r: httpx.Response(500, stream=ErrStream(), headers={"content-type": "application/json"}),
        )
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.content, err_body)

    def test_stream_true_passthrough_sse(self):
        chunks = [
            b"data: {\"choices\":[{\"delta\":{\"content\":\"Hel\"}}]}\n\n",
            b"data: {\"choices\":[{\"delta\":{\"content\":\"lo\"}}]}\n\n",
            b"data: [DONE]\n\n",
        ]

        class Body(httpx.AsyncByteStream):
            async def __aiter__(self):
                for c in chunks:
                    yield c

        response, calls = self.drive_app(
            {
                "method": "POST",
                "url": "/v1/chat/completions",
                "headers": self.auth(),
                "json": {"model": "m", "messages": [], "stream": True},
            },
            lambda r: httpx.Response(
                200, stream=Body(), headers={"content-type": "text/event-stream", "cache-control": "no-cache"}
            ),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "text/event-stream")
        self.assertEqual(response.headers["cache-control"], "no-cache")
        self.assertEqual(response.content, b"".join(chunks))
        sent = json.loads(calls[0].content)
        self.assertTrue(sent["stream"])
        self.assertEqual(sent["model"], "Canonical-Model-9")

    def test_misconfigured_model_returns_500_json(self):
        saved = os.environ.get("SHIM_UPSTREAM_MODEL")
        try:
            shim = load_shim(dict(DEFAULT_TEST_ENV, SHIM_UPSTREAM_MODEL=""))
            shim.refresh_env()
            shim.ENV["SHIM_UPSTREAM_MODEL"] = ""
            shim.HTTP_CLIENT = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: self.fail("no upstream call")))
            with TestClient(shim.app) as client:
                response = client.post(
                    "/v1/chat/completions",
                    headers={"authorization": "Bearer shim-key-value"},
                    json={"model": "m", "messages": []},
                )
        finally:
            if saved is not None:
                os.environ["SHIM_UPSTREAM_MODEL"] = saved
        self.assertEqual(response.status_code, 500)
        self.assertIn("SHIM_UPSTREAM_MODEL", response.json()["error"]["message"])

    # -- structured translation ---------------------------------------------

    def test_json_schema_happy_path(self):
        reply = "Here is the result:\n```json\n" + json.dumps({"observations": [{"text": "u said hi"}]}) + "\n```"
        response, calls = self.drive_app(
            {
                "method": "POST",
                "url": "/v1/chat/completions",
                "headers": self.auth(),
                "json": {
                    "model": "m",
                    "messages": [{"role": "user", "content": "derive"}],
                    "response_format": {"type": "json_schema", "json_schema": {"name": "obs", "schema": DERIVER_SCHEMA, "strict": True}},
                },
            },
            lambda r: httpx.Response(200, json=openai_body(reply)),
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        content = data["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        Draft202012Validator(DERIVER_SCHEMA).validate(parsed)
        self.assertEqual(data["id"], "chatcmpl-1")  # upstream-shaped body preserved
        sent = json.loads(calls[0].content)
        self.assertNotIn("response_format", sent)  # stripped
        last = sent["messages"][-1]
        self.assertEqual(last["role"], "system")  # instructions folded
        self.assertIn("JSON Schema", last["content"])

    def test_json_object_mode_validates_object_only(self):
        response, calls = self.drive_app(
            {
                "method": "POST",
                "url": "/v1/chat/completions",
                "headers": self.auth(),
                "json": {"model": "m", "messages": [{"role": "user", "content": "hi"}], "response_format": {"type": "json_object"}},
            },
            lambda r: httpx.Response(200, json=openai_body('{"a": 1}')),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.json()["choices"][0]["message"]["content"]), {"a": 1})

    def test_repair_retry_then_success(self):
        replies = ["not json at all", '{"observations": []}', "never used"]
        seen = {"n": 0}

        def handler(request):
            idx = seen["n"]
            seen["n"] += 1
            sent = json.loads(request.content)
            return httpx.Response(200, json=openai_body(replies[idx]))

        response, calls = self.drive_app(
            {
                "method": "POST",
                "url": "/v1/chat/completions",
                "headers": self.auth(),
                "json": {
                    "model": "m",
                    "messages": [{"role": "user", "content": "derive"}],
                    "response_format": {"type": "json_schema", "json_schema": {"name": "o", "schema": DERIVER_SCHEMA}},
                },
            },
            handler,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(seen["n"], 2)  # initial + one repair retry
        retry_sent = json.loads(calls[1].content)
        tail = retry_sent["messages"][-1]
        self.assertEqual(tail["role"], "user")
        self.assertIn("not json at all", tail["content"])  # prior invalid output echoed
        self.assertIn("Validation error", tail["content"])

    def test_repair_retries_exhausted_502(self):
        seen = {"n": 0}

        def handler(request):
            seen["n"] += 1
            return httpx.Response(200, json=openai_body("still not json"))

        response, calls = self.drive_app(
            {
                "method": "POST",
                "url": "/v1/chat/completions",
                "headers": self.auth(),
                "json": {"model": "m", "messages": [], "response_format": {"type": "json_object"}},
            },
            handler,
        )
        self.assertEqual(response.status_code, 502)
        self.assertEqual(seen["n"], 3)  # 1 + SHIM_MAX_JSON_RETRIES
        err = response.json()["error"]
        self.assertEqual(err["type"], "upstream_validation_error")
        self.assertIn("3 attempt", err["message"])

    def test_structured_upstream_http_error_propagates(self):
        response, calls = self.drive_app(
            {
                "method": "POST",
                "url": "/v1/chat/completions",
                "headers": self.auth(),
                "json": {"model": "m", "messages": [], "response_format": {"type": "json_object"}},
            },
            lambda r: httpx.Response(400, json={"error": {"message": "engine hates you"}}),
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["message"], "engine hates you")
        self.assertEqual(len(calls), 1)  # upstream failure is not retried

    def test_text_response_format_is_stripped_and_passed_through(self):
        outbound = json.dumps(openai_body("plain")).encode()
        response, calls = self.drive_app(
            {
                "method": "POST",
                "url": "/v1/chat/completions",
                "headers": self.auth(),
                "json": {"model": "m", "messages": [], "response_format": {"type": "text"}},
            },
            lambda r: httpx.Response(200, content=outbound, headers={"content-type": "application/json"}),
        )
        self.assertEqual(response.content, outbound)
        sent = json.loads(calls[0].content)
        self.assertNotIn("response_format", sent)

    # -- timeout contract -----------------------------------------------------

    def test_client_timeout_read_component_matches_env(self):
        shim = self.shim
        shim.refresh_env()
        timeout = shim._default_timeout()
        self.assertGreaterEqual(timeout.read, 900)
        # requirement 5 / parent card: >= 600s even if compose lowers the env
        shim.ENV["SHIM_TIMEOUT_SECONDS"] = "600"
        self.assertGreaterEqual(shim._default_timeout().read, 600)

    def test_auth_constant_time_path_is_reachable(self):
        # The endpoint must route through check_bearer_value (not a bare ==)
        # so timing side channels stay closed; assert the module-level symbol
        # is used by the auth gate via monkeypatch.
        original = self.shim.check_bearer_value
        used = {"called": 0}

        def wrapper(authorization, expected_key):
            used["called"] += 1
            return original(authorization, expected_key)

        self.shim.check_bearer_value = wrapper
        try:
            response, _ = self.drive_app(
                {"method": "GET", "url": "/v1/models", "headers": self.auth()},
                lambda r: httpx.Response(200, json={"object": "list", "data": []}),
            )
        finally:
            self.shim.check_bearer_value = original
        self.assertEqual(response.status_code, 200)
        self.assertGreaterEqual(used["called"], 1)


class DockerfileTests(unittest.TestCase):
    """Static contract on the image build file."""

    @classmethod
    def setUpClass(cls):
        cls.dockerfile = (HERE.parent / "files" / "Dockerfile").read_text()

    def test_pins_all_four_libs(self):
        for pkg in ("fastapi==", "uvicorn==", "httpx==", "jsonschema=="):
            self.assertIn(pkg, self.dockerfile)
        self.assertIn("pip install --no-cache-dir", self.dockerfile)
        self.assertIn("python:3.12-slim", self.dockerfile)

    def test_cmd_runs_uvicorn_on_shim_app(self):
        self.assertIn("uvicorn shim:app", self.dockerfile)
        self.assertIn("0.0.0.0", self.dockerfile)


class DisconnectTests(unittest.TestCase):
    """Client-disconnect propagation on the non-stream and stream paths.

    starlette's TestClient cannot deliver ``http.disconnect`` while a handler
    is in flight, so these drive the ASGI app directly: a controllable receive
    channel flips to disconnect on demand, and the fake upstream returns a
    body stream that blocks until cancelled and records its aclose(). Each
    scenario proves the in-flight upstream operation is cancelled, the
    response is closed deterministically, and the shim returns 499 (or, for
    streaming, ends the body at the disconnect point).
    """

    @classmethod
    def setUpClass(cls):
        if not WEB_TEST_DEPS:
            raise unittest.SkipTest("disconnect tests need httpx + starlette")
        cls.shim = load_shim(DEFAULT_TEST_ENV)

    def _scenario(self, client_body, chunks=(b'{"a": 1}',), streaming=False):
        """Run one POST /v1/chat/completions that the client abandons.

        Returns (status, delivered_body, upstream_calls, flags) where flags
        reports cancelled/closed on the fake upstream stream. When
        ``streaming`` is set, disconnect fires as the first SSE chunk is
        delivered instead of while the upstream body blocks.
        """
        shim = self.shim
        shim.refresh_env()
        ev = {
            "started": asyncio.Event(),
            "cancelled": False,
            "closed": False,
            "disconnect": False,
        }
        calls = {"n": 0}

        class UpstreamBody(httpx.AsyncByteStream):
            async def __aiter__(self):
                if streaming:
                    # First chunk flows immediately; the generator then parks
                    # until the client has walked away, so the next check in
                    # _stream_upstream sees the disconnect and stops pulling.
                    yield chunks[0]
                    ev["started"].set()
                    while not ev["disconnect"]:
                        await asyncio.sleep(0.005)
                    for chunk in chunks[1:]:
                        yield chunk
                    return
                ev["started"].set()
                try:
                    await asyncio.sleep(60)
                    yield b"never"
                except asyncio.CancelledError:
                    ev["cancelled"] = True
                    raise

            async def aclose(self):
                ev["closed"] = True

        def handler(request):
            calls["n"] += 1
            return httpx.Response(
                200,
                stream=UpstreamBody(),
                headers={"content-type": "text/event-stream" if streaming else "application/json"},
            )

        shim.HTTP_CLIENT = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            timeout=shim._default_timeout(),
            headers=shim._upstream_headers(),
        )
        body_bytes = json.dumps(client_body).encode()
        state = {"body_sent": False}

        async def receive():
            if not state["body_sent"]:
                state["body_sent"] = True
                return {"type": "http.request", "body": body_bytes, "more_body": False}
            while not ev["disconnect"]:
                await asyncio.sleep(0.005)
            return {"type": "http.disconnect"}

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/chat/completions",
            "raw_path": b"/v1/chat/completions",
            "query_string": b"",
            "root_path": "",
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
            "headers": [
                (b"host", b"testserver"),
                (b"authorization", b"Bearer shim-key-value"),
                (b"content-type", b"application/json"),
            ],
        }
        result = {"status": None, "body": b""}

        async def send(message):
            if message["type"] == "http.response.start":
                result["status"] = message["status"]
            elif message["type"] == "http.response.body":
                chunk = message.get("body", b"")
                if streaming and chunk and not ev["disconnect"]:
                    # Client walks away right after the first delivered chunk.
                    ev["disconnect"] = True
                result["body"] += chunk

        async def run():
            task = asyncio.ensure_future(shim.app(scope, receive, send))
            await asyncio.wait_for(ev["started"].wait(), timeout=5)
            if not streaming:
                ev["disconnect"] = True
            # Watchers poll is_disconnected every 50ms; 5s is generous.
            await asyncio.wait_for(task, timeout=5)

        try:
            asyncio.run(run())
        finally:
            client, shim.HTTP_CLIENT = shim.HTTP_CLIENT, None
            asyncio.run(client.aclose())
        return result["status"], result["body"], calls["n"], ev

    def test_structured_disconnect_cancels_and_closes_upstream(self):
        body = {
            "model": "m",
            "messages": [{"role": "user", "content": "derive"}],
            "response_format": {"type": "json_object"},
        }
        status, delivered, calls, ev = self._scenario(body)
        self.assertTrue(ev["cancelled"], "blocked upstream read was not cancelled")
        self.assertTrue(ev["closed"], "upstream response was not closed")
        self.assertEqual(status, 499)
        self.assertEqual(calls, 1)  # no repair attempt after the client left
        err = json.loads(delivered)
        self.assertEqual(err["error"]["type"], "api_error")
        self.assertIn("disconnected", err["error"]["message"])

    def test_plain_nonstream_disconnect_cancels_and_closes_upstream(self):
        body = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
        status, delivered, calls, ev = self._scenario(body)
        self.assertTrue(ev["cancelled"], "blocked upstream read was not cancelled")
        self.assertTrue(ev["closed"], "upstream response was not closed")
        self.assertEqual(status, 499)
        self.assertEqual(calls, 1)
        self.assertIn("disconnected", json.loads(delivered)["error"]["message"])

    def test_stream_disconnect_stops_body_and_closes_upstream(self):
        sse = [
            b"data: {\"choices\":[{\"delta\":{\"content\":\"Hel\"}}]}\n\n",
            b"data: [DONE]\n\n",
        ]
        body = {"model": "m", "messages": [], "stream": True}
        status, delivered, calls, ev = self._scenario(body, chunks=sse, streaming=True)
        self.assertTrue(ev["closed"], "upstream stream was not closed on disconnect")
        self.assertEqual(status, 200)
        self.assertEqual(calls, 1)
        # Only the first chunk is delivered; [DONE] generation is aborted.
        self.assertEqual(delivered, sse[0])

    def test_guarded_prefers_completed_work_over_disconnect(self):
        # Race-tie contract: work that already finished must not be discarded
        # because the client closed in the same tick.
        shim = self.shim

        class FakeReq:
            async def is_disconnected(self):
                return True

        async def done():
            return "value"

        async def run():
            return await shim._guarded(done(), FakeReq())

        self.assertEqual(asyncio.run(asyncio.wait_for(run(), timeout=5)), "value")


if __name__ == "__main__":
    unittest.main()
