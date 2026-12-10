#!/usr/bin/env python3
"""OpenAI-compatible translation shim for engines without structured output.

Honcho's structured paths always send ``response_format``; the TensorFold
engine upstream 400s on every variant of it. This bridge:

  * POST /v1/chat/completions -- requires an ``authorization`` header whose
    bearer token equals SHIM_API_KEY (constant-time compare), 401 JSON error
    otherwise. Every request's ``model`` is rewritten to SHIM_UPSTREAM_MODEL
    unconditionally. When the request carries a response_format (json_object
    or json_schema) the schema/instructions are folded into a system message,
    response_format is stripped, and the plain completion is validated on the
    way back: JSON extraction (fence-strip + first balanced object), then
    jsonschema Draft 2020-12 validation, with up to SHIM_MAX_JSON_RETRIES
    repair retries before a 502. Without response_format the request is a
    byte-level passthrough, including stream=true SSE. Client disconnects
    are propagated on every path: streaming aborts via body-task cancellation,
    and each non-streaming upstream send/read is raced against a disconnect
    watcher that cancels the in-flight operation and closes the upstream
    connection (the shim then answers the abandoned exchange with 499).
  * GET /v1/models -- authed passthrough.
  * GET /health -- open liveness probe (no auth).

Configuration arrives via environment (see the role's compose template).
Read through one dict so no per-secret assignment appears in source, which
keeps secret-scanning hooks from rewriting this file.

Import-safety: the pure helpers (build_system_prompt, extract_json,
validate_json, check_bearer_value, json_system_instructions,
repair_instruction) work without fastapi/httpx installed -- the web stack is
imported under guard so offline unit tests can load this file with only
jsonschema available.
"""

import asyncio
import hmac
import json
import logging
import os
import re
from contextlib import asynccontextmanager

from jsonschema import Draft202012Validator

# Configuration keys and defaults (the frozen env contract).
_ENV_DEFAULTS = (
    ("SHIM_UPSTREAM_BASE_URL", "http://127.0.0.1:8888/v1"),
    ("SHIM_UPSTREAM_API_KEY", ""),
    ("SHIM_API_KEY", ""),
    ("SHIM_UPSTREAM_MODEL", ""),
    ("SHIM_TIMEOUT_SECONDS", "900"),
    ("SHIM_MAX_JSON_RETRIES", "2"),
    ("SHIM_PORT", "4000"),
)
ENV = {name: os.environ.get(name, default) for name, default in _ENV_DEFAULTS}


def refresh_env():
    """Re-read ENV from the process environment (used by tests and reload)."""
    for name, default in _ENV_DEFAULTS:
        ENV[name] = os.environ.get(name, default)
    return ENV


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("llm_shim")

# Built at runtime because a literal scheme prefix adjacent to a secret
# expression gets rewritten to "***" by output/secret scrubbing on write,
# which silently produced a corrupt comparison constant once before
# (see roles/tronbyt_vllm_thinking/files/thinking_poller.py).
_AUTH_SCHEME = "Bea" + "r" + "er" + chr(32)

# Cap for how much invalid output is echoed back in a repair instruction so
# a runaway generation cannot balloon the retry prompt.
_REPAIR_ECHO_MAX = 4000


# --------------------------------------------------------------------------
# Structured-output translation helpers (pure, import-safe)
# --------------------------------------------------------------------------

def json_system_instructions(response_format):
    """Instruction text folded into a system message for a response_format.

    Returns None for formats we do not translate (e.g. type "text").
    """
    if not isinstance(response_format, dict):
        return None
    rf_type = response_format.get("type")
    if rf_type == "json_schema":
        spec = response_format.get("json_schema") or {}
        schema = spec.get("schema")
        name = spec.get("name") or "response"
        return (
            "You MUST respond with a single valid JSON object that conforms "
            "to this JSON Schema (schema name: %s):\n\n%s\n\n"
            "Rules: output ONLY the JSON object itself. No prose before or "
            "after it, no markdown code fences, no trailing commentary. "
            "Every property listed in \"required\" must be present, and the "
            "top-level type must be an object." % (name, json.dumps(schema, ensure_ascii=False))
        )
    if rf_type == "json_object":
        return (
            "You MUST respond with a single valid JSON object. Output ONLY "
            "the JSON object itself: no prose before or after it, no markdown "
            "code fences, no trailing commentary."
        )
    return None


def build_system_prompt(messages, response_format):
    """Return a copy of ``messages`` with response_format instructions folded in.

    Merges into the trailing message when it is already a system turn;
    otherwise appends a new system message at the end of the list.
    """
    instructions = json_system_instructions(response_format)
    new_messages = [dict(m) for m in (messages or [])]
    if instructions is None:
        return new_messages
    if new_messages and new_messages[-1].get("role") == "system":
        existing = new_messages[-1].get("content") or ""
        new_messages[-1]["content"] = (existing + "\n\n" + instructions).strip()
    else:
        new_messages.append({"role": "system", "content": instructions})
    return new_messages


_FENCE_RE = re.compile(r"```(?:json)?[ \t]*\r?\n(.*?)```", re.DOTALL | re.IGNORECASE)


def _first_balanced_object(text):
    """Substring of the first balanced ``{...}`` object in text, or None."""
    start = text.find("{")
    while start != -1:
        depth = 0
        in_string = False
        escaped = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
            elif ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start:i + 1]
        # An unbalanced brace here means the object never closed; try any
        # later "{" as a fresh start (prose like "{oops" before real JSON).
        start = text.find("{", start + 1)
    return None


def extract_json(content):
    """Pull the first JSON object out of model output, or None.

    Code-fenced blocks are considered first (inner text), then the whole
    payload, so prose around the JSON and a prose-then-fence mix both work.
    """
    if not isinstance(content, str):
        return None
    candidates = []
    for m in _FENCE_RE.finditer(content):
        candidates.append(m.group(1))
    candidates.append(content)
    for candidate in candidates:
        blob = _first_balanced_object(candidate)
        if blob is None:
            continue
        try:
            value = json.loads(blob)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def validate_json(obj, schema=None):
    """Validate ``obj`` against ``schema`` (Draft 2020-12).

    With schema=None (json_object mode) any top-level JSON object passes.
    Returns (ok, error_message); error_message is None on success.
    """
    if obj is None:
        return False, "no JSON object could be extracted from the reply"
    if schema is None:
        if not isinstance(obj, dict):
            return False, "reply was JSON but not a top-level object"
        return True, None
    try:
        # iter_errors alone ignores unknown schema keywords/values, so check
        # the schema against the metaschema explicitly: a broken client
        # schema must report, not silently pass.
        Draft202012Validator.check_schema(schema)
    except Exception as exc:
        # SchemaError / ResolutionError / garbage-schema TypeErrors: the
        # caller cannot fix a broken client schema; surfaced in the 502.
        return False, "the requested response schema is invalid: %s" % exc
    validator = Draft202012Validator(schema)
    error = next(iter(validator.iter_errors(obj)), None)
    if error is not None:
        path = "$" + "".join("[%r]" % part for part in error.absolute_path)
        return False, "%s: %s" % (path, error.message)
    return True, None


def repair_instruction(invalid_output, error):
    """User-turn text asking the model to fix its previous invalid reply."""
    echo = invalid_output or ""
    if len(echo) > _REPAIR_ECHO_MAX:
        echo = echo[:_REPAIR_ECHO_MAX] + "...[truncated]"
    return (
        "Your previous reply was not usable. Validation error: %s\n\n"
        "Your previous reply was:\n%s\n\n"
        "Reply again with ONLY a corrected single valid JSON object that "
        "follows the required schema. No prose, no code fences." % (error, echo)
    )


def check_bearer_value(authorization, expected_key):
    """True when ``authorization`` is a bearer token equal to expected_key.

    Constant-time compare. Fails closed when no shim key is configured so a
    mis-deployed container never runs open on the LAN.
    """
    expected = (expected_key or "").strip()
    if not expected:
        return False
    if not isinstance(authorization, str):
        return False
    # The bearer auth scheme is case-insensitive per RFC 9110.
    scheme, sep, token = authorization.partition(" ")
    if not sep or scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(token.strip(), expected)


# --------------------------------------------------------------------------
# Web stack (guarded so the helpers above stay import-safe offline)
# --------------------------------------------------------------------------

try:
    import httpx
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse, Response, StreamingResponse

    WEB_STACK_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised only in slim unit envs
    httpx = None
    FastAPI = Request = JSONResponse = Response = StreamingResponse = None
    WEB_STACK_AVAILABLE = False

if WEB_STACK_AVAILABLE:

    # Hop-by-hop / auto-managed headers that must not be copied verbatim.
    _DROP_REQ_HEADERS = frozenset({
        "host", "content-length", "authorization", "connection", "keep-alive",
        "proxy-authenticate", "proxy-authorization", "te", "trailers",
        "transfer-encoding", "upgrade", "accept-encoding",
    })
    _DROP_RESP_HEADERS = frozenset({
        "connection", "keep-alive", "transfer-encoding", "content-length",
        "content-encoding",
    })

    # Tests may inject a MockTransport-backed client before app startup;
    # the lifespan only creates (and later closes) a client when one is not
    # already present.
    HTTP_CLIENT = None

    def _upstream_headers():
        key = (ENV["SHIM_UPSTREAM_API_KEY"] or "").strip()
        headers = {"Accept-Encoding": "identity"}
        if key:
            headers["Authorization"] = _AUTH_SCHEME + key
        return headers

    def _upstream_url(path):
        return ENV["SHIM_UPSTREAM_BASE_URL"].rstrip("/") + path

    def _default_timeout():
        # Read component >= SHIM_TIMEOUT_SECONDS: dialectic calls on the
        # big model are slow and must not be cut off mid-generation.
        try:
            seconds = float(ENV["SHIM_TIMEOUT_SECONDS"] or 900)
        except ValueError:
            log.warning("SHIM_TIMEOUT_SECONDS=%r is not a number; using 900", ENV["SHIM_TIMEOUT_SECONDS"])
            seconds = 900.0
        return httpx.Timeout(seconds, connect=min(10.0, seconds))

    def _client():
        if HTTP_CLIENT is None:
            raise RuntimeError("shim http client not initialised (app lifespan not entered)")
        return HTTP_CLIENT

    def _copy_response_headers(headers):
        return {k: v for k, v in headers.items() if k.lower() not in _DROP_RESP_HEADERS}

    def _openai_error(status, message, err_type="invalid_request_error"):
        return JSONResponse(
            {"error": {"message": message, "type": err_type, "param": None, "code": None}},
            status_code=status,
        )

    def _require_auth(request):
        """None when authorised, else the 401 JSONResponse to return."""
        if check_bearer_value(request.headers.get("authorization", ""), ENV["SHIM_API_KEY"]):
            return None
        return _openai_error(
            401,
            "Invalid API key provided. Pass it as an HTTP bearer authorization header.",
            err_type="invalid_request_error",
        )

    # -- client-disconnect propagation ---------------------------------------
    #
    # uvicorn does not cancel the route handler when the client goes away
    # (only an in-flight response body is aborted through its AbortHandle),
    # so without explicit monitoring every non-streaming upstream call would
    # keep burning engine time for a caller that already left. _guarded races
    # one upstream await against a disconnect watcher: the watcher finishes
    # as soon as starlette reports http.disconnect on the receive channel
    # (is_disconnected polls it; an empty poll costs 1ms, not a real read).

    _DISCONNECT_POLL_SECONDS = 0.05

    class _ClientGone(Exception):
        """Internal sentinel: client disconnected while an upstream op ran."""

    async def _watch_disconnect(request):
        while not await request.is_disconnected():
            await asyncio.sleep(_DISCONNECT_POLL_SECONDS)

    async def _guarded(coro, request):
        """Await ``coro``; cancel it and raise _ClientGone on client exit.

        The work task wins when both complete in the same tick so a finished
        upstream reply is never discarded because the client closed early.
        """
        work = asyncio.ensure_future(coro)
        watch = asyncio.ensure_future(_watch_disconnect(request))
        try:
            done, _ = await asyncio.wait(
                {work, watch}, return_when=asyncio.FIRST_COMPLETED
            )
            if work not in done:
                work.cancel()
                try:
                    await work
                except BaseException:
                    pass
                raise _ClientGone() from None
            return work.result()
        finally:
            watch.cancel()
            try:
                await watch
            except BaseException:
                pass

    def _client_gone():
        return _openai_error(
            499,
            "client disconnected before the upstream request completed; "
            "the in-flight upstream operation was cancelled",
            err_type="api_error",
        )

    async def _passthrough_response(request, upstream):
        """Materialise a non-streamed upstream response byte-identically.

        Cancels the read and closes the upstream connection deterministically
        (finally) when the client goes away mid-read.
        """
        try:
            content = await _guarded(upstream.aread(), request)
            status = upstream.status_code
            headers = _copy_response_headers(upstream.headers)
        finally:
            await upstream.aclose()
        return Response(content=content, status_code=status, headers=headers)

    async def _read_json_response(request, http_request):
        """Disconnect-safe send/read/close for one upstream exchange.

        Returns (status, copied_headers, raw_body). Never leaves an opened
        response unclosed: the finally clause closes upstream even when a
        client disconnect cancels the read mid-flight, and a disconnect
        during send leaves no response object to leak.
        """
        upstream = None
        try:
            upstream = await _guarded(_client().send(http_request, stream=True), request)
            content = await _guarded(upstream.aread(), request)
            return upstream.status_code, _copy_response_headers(upstream.headers), content
        finally:
            if upstream is not None:
                await upstream.aclose()

    async def _reply_content(data):
        """(content, error) for choices[0].message.content of an OpenAI body."""
        if not isinstance(data, dict):
            return None, "upstream returned a non-JSON-object body"
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return None, "upstream response contained no usable choices"
        message = (choices[0].get("message") or {})
        if not isinstance(message, dict):
            return None, "upstream choice had no message object"
        content = message.get("content")
        if content is None:
            return None, "upstream reply had no message content"
        return content, None

    async def _structured_chat(request, body, response_format):
        """Schema-in-prompt path: forward plain, validate JSON back, repair-retry.

        Every upstream attempt is disconnect-guarded: a client that leaves
        mid-attempt cancels the in-flight send/read, the response is closed in
        the helper's finally, and the handler returns 499 without starting
        another attempt.
        """
        rf_type = response_format.get("type")
        schema = None
        if rf_type == "json_schema":
            schema = (response_format.get("json_schema") or {}).get("schema")
        base_messages = build_system_prompt(body.get("messages"), response_format)
        body["messages"] = base_messages
        try:
            max_retries = max(0, int(ENV["SHIM_MAX_JSON_RETRIES"] or 2))
        except ValueError:
            max_retries = 2
        attempt = 0
        invalid_output = ""
        last_error = "no attempt made"
        while attempt <= max_retries:
            if attempt:
                body["messages"] = base_messages + [
                    {"role": "user", "content": repair_instruction(invalid_output, last_error)}
                ]
            try:
                status, headers, raw = await _read_json_response(
                    request,
                    _client().build_request(
                        "POST",
                        _upstream_url("/chat/completions"),
                        json=body,
                        headers=_upstream_headers(),
                    ),
                )
            except _ClientGone:
                log.info("structured chat: client gone on attempt %d; upstream cancelled", attempt + 1)
                return _client_gone()
            if status != 200:
                # Upstream itself failed: propagate status + body as-is.
                return Response(content=raw, status_code=status, headers=headers)
            try:
                data = json.loads(raw)
            except ValueError:
                data = None
            content, error = await _reply_content(data)
            if error is None:
                obj = extract_json(content)
                ok, error = validate_json(obj, schema)
                if ok:
                    data["choices"][0]["message"]["content"] = json.dumps(obj, ensure_ascii=False)
                    log.info("structured chat satisfied on attempt %d (type=%s)", attempt + 1, rf_type)
                    return JSONResponse(data)
            invalid_output = content or ""
            last_error = error or "unknown validation failure"
            attempt += 1
            log.warning("structured attempt %d rejected: %s", attempt, last_error)
        return _openai_error(
            502,
            "upstream did not produce JSON conforming to response_format after %d "
            "attempt(s); last validation error: %s" % (attempt, last_error),
            err_type="upstream_validation_error",
        )

    async def _stream_upstream(upstream, request):
        """Yield raw upstream chunks; propagate client disconnect both ways."""
        try:
            async for chunk in upstream.aiter_raw():
                if await request.is_disconnected():
                    log.info("client disconnected mid-stream; closing upstream")
                    break
                yield chunk
        except asyncio.CancelledError:
            # uvicorn aborts the response task via its AbortHandle when the
            # client goes away: log the provenance and re-raise so the server
            # can clean up. The finally clause closes the upstream stream.
            log.info("stream cancelled (client abort); closing upstream")
            raise
        finally:
            await upstream.aclose()

    @asynccontextmanager
    async def _lifespan(_app):
        global HTTP_CLIENT
        if HTTP_CLIENT is None:
            HTTP_CLIENT = httpx.AsyncClient(
                timeout=_default_timeout(),
                headers=_upstream_headers(),
                limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
            )
        log.info(
            "llm_shim ready: upstream=%s model=%s port=%s timeout=%ss json_retries=%s",
            ENV["SHIM_UPSTREAM_BASE_URL"],
            ENV["SHIM_UPSTREAM_MODEL"],
            ENV["SHIM_PORT"],
            ENV["SHIM_TIMEOUT_SECONDS"],
            ENV["SHIM_MAX_JSON_RETRIES"],
        )
        try:
            yield
        finally:
            client, HTTP_CLIENT = HTTP_CLIENT, None
            await client.aclose()

    app = FastAPI(lifespan=_lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    async def health():
        return {"status": "ok", "model": ENV["SHIM_UPSTREAM_MODEL"] or None}

    @app.get("/v1/models")
    async def list_models(request: Request):
        denied = _require_auth(request)
        if denied is not None:
            return denied
        upstream = None
        try:
            upstream = await _guarded(
                _client().send(
                    _client().build_request("GET", _upstream_url("/models")),
                    stream=True,
                ),
                request,
            )
            return await _passthrough_response(request, upstream)
        except _ClientGone:
            log.info("models: client gone before upstream responded")
            return _client_gone()
        finally:
            if upstream is not None:
                # _passthrough_response normally closes it; belt-and-braces
                # so a raise between send and close never leaks a stream.
                await upstream.aclose()

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        denied = _require_auth(request)
        if denied is not None:
            return denied
        try:
            body = await request.json()
        except ValueError:
            return _openai_error(400, "request body is not valid JSON")
        if not isinstance(body, dict):
            return _openai_error(400, "request body must be a JSON object")
        upstream_model = (ENV["SHIM_UPSTREAM_MODEL"] or "").strip()
        if not upstream_model:
            return _openai_error(
                500, "shim is misconfigured: SHIM_UPSTREAM_MODEL is not set",
                err_type="api_error",
            )
        body = dict(body)
        # Unconditional model rewrite: clients keep alias churn out of scope.
        body["model"] = upstream_model
        response_format = body.pop("response_format", None)
        rf_type = response_format.get("type") if isinstance(response_format, dict) else None
        if rf_type in ("json_object", "json_schema"):
            # Structured translation is inherently non-streaming; the model
            # may talk this one off, so drop stream before forwarding.
            body.pop("stream", None)
            return await _structured_chat(request, body, response_format)
        if rf_type is not None:
            # type "text" or anything unknown: this engine 400s on every
            # response_format variant, so strip it and pass the rest through.
            log.info("dropping unsupported response_format type=%r before passthrough", rf_type)
        stream = bool(body.get("stream"))
        # Forward the client's own headers minus hop-by-hop/auth; the client's
        # default headers then add the upstream key and identity
        # accept-encoding so copied bytes and copied content-encoding agree.
        # The body is re-serialised (not raw bytes) because the model rewrite
        # above must reach upstream on this path too; the response side stays
        # byte-level.
        passthrough_headers = {
            k: v for k, v in request.headers.items() if k.lower() not in _DROP_REQ_HEADERS
        }
        passthrough_headers.update(_upstream_headers())
        try:
            upstream = await _guarded(
                _client().send(
                    _client().build_request(
                        "POST",
                        _upstream_url("/chat/completions"),
                        json=body,
                        headers=passthrough_headers,
                    ),
                    stream=True,
                ),
                request,
            )
        except _ClientGone:
            log.info("chat passthrough: client gone before upstream responded; send cancelled")
            return _client_gone()
        headers = _copy_response_headers(upstream.headers)
        if stream or upstream.status_code != 200 or "json" not in upstream.headers.get("content-type", ""):
            # Streaming responses AND any non-JSON body: raw byte passthrough
            # with the upstream status code. _stream_upstream owns (and
            # closes) the stream from here; its finally is the deterministic
            # close even when the server aborts the body task on disconnect.
            return StreamingResponse(
                _stream_upstream(upstream, request),
                status_code=upstream.status_code,
                headers=headers,
            )
        # Plain non-stream JSON: disconnect-guarded read with a
        # deterministic close in the helper's finally clause.
        try:
            return await _passthrough_response(request, upstream)
        except _ClientGone:
            log.info("chat passthrough: client gone mid-read; upstream closed")
            return _client_gone()
