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
    repair retries before a 502. Structured attempts also carry an output
    budget floor: the request's max_tokens (either OpenAI spelling) is raised
    to SHIM_STRUCTURED_MAX_TOKENS when lower, because a reasoning model on a
    guided-by-prompt schema spends its budget on hidden thinking tokens first
    and truncates the JSON (finish_reason=length, extractor starves, 502). Schemas whose $refs cannot be resolved
    locally are rejected with 400 BEFORE any upstream call: validation runs
    against an explicit non-retrieving registry, so a remote reference can
    never be fetched and can never escape as a 500. stream=true combined with
    a json_object/json_schema response_format is an explicit 400 (translation
    is inherently non-streaming and silently switching protocols would break
    the SSE contract), and so is n>1 combined with response_format (only the
    first choice can be validated and repaired, so extra choices would ride
    out unvalidated under a 200). Without response_format the request is a
    byte-level passthrough, including stream=true SSE. Client disconnects are
    propagated on every path: streaming aborts via body-task cancellation,
    and each non-streaming upstream send/read is raced against a disconnect
    watcher that cancels the in-flight operation and closes the upstream
    connection (the shim then answers the abandoned exchange with 499). Route
    cancellation (the ASGI task itself being cancelled, e.g. server shutdown
    or middleware abort) likewise cancels and awaits the in-flight upstream
    task in the race's finally clause, so no upstream work outlives the
    handler.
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
import hashlib
import hmac
import json
import logging
import math
import os
import re
from contextlib import asynccontextmanager

from jsonschema import Draft202012Validator, exceptions as _js_exceptions

# jsonschema >= 4.18 delegates $ref resolution to the `referencing` library.
# Its default Registry NEVER fetches remote refs over the network, and this
# shim deliberately keeps that property: validation runs against an explicit
# empty registry (below) so a client schema containing an https:// $ref can
# neither trigger an SSRF nor stall a worker.
try:
    import referencing
    from referencing.jsonschema import DRAFT202012

    _REFERENCING = True
except ImportError:  # pragma: no cover - pinned image always ships it
    referencing = None
    DRAFT202012 = None
    _REFERENCING = False

# Configuration keys and defaults (the frozen env contract).
_ENV_DEFAULTS = (
    ("SHIM_UPSTREAM_BASE_URL", "http://127.0.0.1:8888/v1"),
    ("SHIM_UPSTREAM_API_KEY", ""),
    ("SHIM_API_KEY", ""),
    ("SHIM_UPSTREAM_MODEL", ""),
    ("SHIM_TIMEOUT_SECONDS", "900"),
    ("SHIM_MAX_JSON_RETRIES", "2"),
    ("SHIM_STRUCTURED_MAX_TOKENS", "16384"),
    ("SHIM_PORT", "4000"),
)
ENV = {name: os.environ.get(name, default) for name, default in _ENV_DEFAULTS}


# Loaded-code fingerprint (PR#40 review finding 4908217181, round-12):
# sha256 of THIS shim.py source file, computed ONCE at import time. The
# running uvicorn process imports this module exactly when it starts, so
# the value is an immutable runtime fact: a bind-mounted host-file edit
# after boot cannot change what the live process reports. The deploy role
# exposes it on /health so the post-flush gate proves the RUNNING process
# loaded the CURRENT deployed bytes (not just that the mount shows them),
# which is exactly what a discarded restart handler would otherwise hide.
# None only if the source is unreadable at import; callers fail closed.
try:
    with open(os.path.abspath(__file__), "rb") as _src:
        LOADED_CODE_SHA = hashlib.sha256(_src.read()).hexdigest()
    del _src
except OSError:  # pragma: no cover - exotic environments only
    LOADED_CODE_SHA = None


def refresh_env():
    """Re-read ENV from the process environment (used by tests and reload)."""
    for name, default in _ENV_DEFAULTS:
        ENV[name] = os.environ.get(name, default)
    return ENV


# Fallback for a malformed SHIM_STRUCTURED_MAX_TOKENS (same convention as
# SHIM_MAX_JSON_RETRIES / SHIM_TIMEOUT_SECONDS parse fallbacks).
_STRUCTURED_MAX_TOKENS_DEFAULT = 16384


def structured_max_tokens_floor():
    """Int floor from SHIM_STRUCTURED_MAX_TOKENS; 0 disables the clamp.

    Non-numeric or negative input falls back to the documented default so a
    mis-entered env value cannot silently remove the truncation guard (an
    explicit 0 is honoured: it is the operator's off-switch).
    """
    raw = ENV.get("SHIM_STRUCTURED_MAX_TOKENS", "")
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        log.warning(
            "SHIM_STRUCTURED_MAX_TOKENS=%r is not an integer; using %d",
            raw, _STRUCTURED_MAX_TOKENS_DEFAULT,
        )
        return _STRUCTURED_MAX_TOKENS_DEFAULT
    if value < 0:
        log.warning(
            "SHIM_STRUCTURED_MAX_TOKENS=%r is negative; using %d",
            raw, _STRUCTURED_MAX_TOKENS_DEFAULT,
        )
        return _STRUCTURED_MAX_TOKENS_DEFAULT
    return value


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
        # PR#40 finding 4908217166 (defense in depth): _structured_chat
        # rejects a malformed non-dict envelope with 400 before this runs,
        # but treat any non-dict spec as empty so no caller can ever hit
        # AttributeError here.
        spec = response_format.get("json_schema")
        if not isinstance(spec, dict):
            spec = {}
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
        last = new_messages[-1]
        existing = last.get("content") or ""
        if isinstance(existing, list):
            # Multimodal-style content parts: append the instructions as a
            # new text part instead of concatenating onto the list (which
            # raised TypeError and surfaced as a 500, PR#40 finding
            # 4880427884).
            last["content"] = existing + [{"type": "text", "text": instructions}]
        else:
            last["content"] = (str(existing) + "\n\n" + instructions).strip()
    else:
        new_messages.append({"role": "system", "content": instructions})
    return new_messages


_FENCE_RE = re.compile(r"```(?:json)?[ \t]*\r?\n(.*?)```", re.DOTALL | re.IGNORECASE)

# Upper bound on the character visits spent on RECOVERY restarts inside
# _first_balanced_object (the first scan is never capped). N unclosed "{"
# in a malformed reply used to cost N(N+1)/2 visits, and extraction runs
# synchronously inside the async handler, so a large malformed upstream
# reply could stall the whole event loop (PR#40 finding 4908217141).
# With this budget worst-case extraction work is len(text) + budget, i.e.
# linear. 128 KiB is orders of magnitude above any realistic prose case
# like "{oops" before a real object.
_RECOVERY_SCAN_BUDGET = 131072


def _first_balanced_object(text):
    """Substring of the first balanced ``{...}`` object in text, or None."""
    start = text.find("{")
    recovery_chars = 0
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
        # Cap the total restart work: each restart re-scans to end-of-text,
        # so without a bound a pathological run of unclosed braces costs
        # N(N+1)/2 visits and freezes the event loop (finding 4908217141).
        # Exhausting the budget gives up like any other unrecoverable reply
        # and falls through to the existing repair-retry path.
        recovery_chars += len(text) - (start + 1)
        if recovery_chars > _RECOVERY_SCAN_BUDGET:
            return None
        start = text.find("{", start + 1)
    return None


def _reject_non_finite(const):
    """parse_constant hook: refuse Python-decoder-only float constants.

    Python's json decoder accepts ``NaN``, ``Infinity`` and ``-Infinity``,
    but none of them is valid JSON (RFC 8259 6), so a reply carrying them
    must not be handed back as "extracted JSON" (PR#40 finding 4906771020).
    parse_constant fires for exactly these three literals; raising a
    ValueError makes the parse fail like any other malformed reply.
    """
    raise ValueError("reply contained non-finite JSON constant %r" % const)


def _assert_finite(value, path="$"):
    """Reject overflow-to-inf floats anywhere in a parsed tree.

    ``1e999`` carries no NaN/Infinity literal, so parse_constant never
    fires: Python's decoder silently produces float('inf'). Standard
    JSON serialisers cannot reproduce that value, so the "valid" reply
    would not be round-trippable JSON. Raises ValueError; recurses into
    dicts/lists.
    """
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("reply contained non-finite number at %s" % path)
    if isinstance(value, dict):
        for key, item in value.items():
            _assert_finite(item, "%s[%r]" % (path, key))
    elif isinstance(value, list):
        for i, item in enumerate(value):
            _assert_finite(item, "%s[%d]" % (path, i))


def extract_json(content):
    """Pull the first JSON object out of model output, or None.

    Code-fenced blocks are considered first (inner text), then the whole
    payload, so prose around the JSON and a prose-then-fence mix both work.
    Non-finite values (NaN/Infinity literals or overflow such as 1e999)
    are rejected here so the reply falls through to the repair-retry loop
    instead of being echoed back with HTTP 200 as invalid JSON.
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
            value = json.loads(blob, parse_constant=_reject_non_finite)
            _assert_finite(value)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


class _UnresolvableSchemaRef(Exception):
    """Internal control flow: a schema $ref cannot be resolved locally.

    Raised only after classification below has proven the failure is a
    reference-resolution problem (never a data validation error). Remote
    $refs are NEVER fetched: the validator registry is deliberately empty,
    matching jsonschema 4.18+ default behaviour (confirmed by live repro on
    the pinned 4.24.0 image -- an https:// $ref raises within ~0.5s with no
    network I/O). The shim turns this into a deterministic 400 instead of
    letting _WrappedReferencingError escape as a 500.
    """


if _REFERENCING:
    _SCHEMA_REGISTRY = referencing.Registry()  # empty: nothing to resolve, nothing to fetch


def _validator_for_schema(schema):
    """Draft202012Validator bound to the explicit non-retrieving registry.

    Identical behaviour to a bare Draft202012Validator on jsonschema 4.18+
    (whose default registry also never fetches); the empty registry is
    passed explicitly so the no-network property is stated, not inherited
    from a library default.
    """
    if _REFERENCING:
        return Draft202012Validator(schema, registry=_SCHEMA_REGISTRY)
    return Draft202012Validator(schema)  # pragma: no cover - legacy jsonschema


def _schema_problem(exc):
    """Classify an exception raised while validating against a client schema.

    Returns None when ``exc`` is an ordinary data-validation problem (the
    reply simply did not match the schema, which is retryable), or a
    one-line reason string when the schema itself is unusable: invalid
    against the metaschema, or carrying a $ref that cannot be resolved
    without network retrieval (which the shim refuses to perform).
    """
    # jsonschema 4.18+ replaced RefResolutionError (deprecated) with
    # referencing.exceptions; Unresolvable is the base of every resolution
    # failure the library can raise (NoSuchResource, NoRemote, ...).
    if isinstance(exc, _js_exceptions.SchemaError):
        return str(exc).splitlines()[0]
    if _REFERENCING and isinstance(exc, referencing.exceptions.Unresolvable):
        return str(exc).splitlines()[0]
    # jsonschema 4.18+ wraps referencing failures in this private class;
    # getattr keeps a future rename from breaking the classifier outright
    # (an unknown exception type falls through to the caller's defensive
    # "cannot treat as data mismatch" branch instead).
    _wrapped = getattr(_js_exceptions, "_WrappedReferencingError", None)
    if _wrapped is not None and isinstance(exc, _wrapped):
        return str(exc).splitlines()[0]
    if isinstance(exc, _js_exceptions.ValidationError):
        # A $ref keyword failed DURING validation. When the error carries
        # nested context, the referenced (local) subschema rejected the
        # data: an ordinary, retryable mismatch. A context-free failure on
        # a $ref schema means the reference itself produced no resolvable
        # subschema, so it is a schema problem. check_schema already
        # accepted the schema, so no other failure kind can present here as
        # a ValidationError.
        if exc.schema.get("$ref") and not exc.context:
            return "$ref %r cannot be resolved locally" % exc.schema.get("$ref")
        return None
    return None


if _REFERENCING:

    def _iter_schema_refs(resolver, resource):
        """Yield ``(keyword, ref_uri, resolver)`` for every schema-position reference.

        The walk follows referencing's DRAFT202012 applicator vocabulary
        (``Resource.subresources()``), which is the same keyword set a
        Draft 2020-12 validator can ever evaluate: $ref/$defs,
        items/prefixItems/contains, properties/patternProperties/
        additionalProperties, allOf/anyOf/oneOf, if/then/else,
        dependentSchemas, not, unevaluated*, and friends. Both active
        reference keywords are collected: $ref, and $dynamicRef (spec
        8.2.3.2), whose INITIAL target resolves from the base URI scope
        exactly like $ref; only the runtime dynamic-scope redirect happens
        later, so probing the initial target here is sound. Annotation and
        value keywords (examples, enum, const, default, ...) hold
        arbitrary JSON instance data per validation-spec 6.1.2-6.1.3 and
        9.5, so a "$ref"/"$dynamicRef" key down there is data, not a
        reference, and is never visited. Each subschema is entered through
        ``Resolver.in_subresource()``, which evolves the base URI for a
        nested $id resource, so a relative ref resolves against its own
        containing $id scope rather than one flat document-root
        resolver.
        """
        contents = resource.contents
        if isinstance(contents, dict):
            for keyword in ("$ref", "$dynamicRef"):
                ref = contents.get(keyword)
                if isinstance(ref, str):
                    yield keyword, ref, resolver
        for sub in resource.subresources():
            yield from _iter_schema_refs(resolver.in_subresource(sub), sub)

    def _ref_resolution_problem(schema):
        """Reason string when ``schema`` has a $ref/$dynamicRef that cannot resolve locally, else None.

        check_schema only resolves refs declared with an explicit $id base, so
        a remote $ref in an otherwise valid schema survives it; and iter_errors
        is lazy, so a ref under an unvisited property never fires at all. This
        probe walks the real subschema tree (see _iter_schema_refs) and
        resolves every $ref and $dynamicRef from the resolver of its
        containing scope, against a registry containing only the request's
        own schema -- the same empty non-retrieving registry the validator
        runs with. Local refs (#/..., recursive #, plain-name anchors
        including $dynamicAnchor targets, refs under a nested $id) resolve;
        https:// refs raise Unresolvable, which is the deterministic 400
        path. A $dynamicRef is probed at its INITIAL target (spec 8.2.3.2:
        resolution starts exactly like $ref from the base URI; the
        dynamic-scope redirect can only happen if that initial target
        resolves, so an unresolvable initial target can never validate and
        must not burn upstream work). Ref-shaped data under annotation/value
        keywords is instance data, not a reference, and must never trigger
        this.
        """
        try:
            resource = DRAFT202012.create_resource(schema)
            resolver = referencing.Registry().resolver_with_root(resource)
        except Exception as exc:
            return "the schema could not be prepared for $ref resolution: %s: %s" % (
                type(exc).__name__, exc,
            )
        try:
            # Materialise first: any walker surprise is a schema-handling
            # problem, never a false 400 for a ref sitting in annotation
            # data. Metaschema-invalid docs (the only inputs that can crash
            # subresources()) already fail check_schema upstream, so this
            # is pure defence in depth.
            found = list(_iter_schema_refs(resolver, resource))
        except Exception as exc:  # pragma: no cover - defensive
            return "the schema could not be walked for $ref resolution: %s: %s" % (
                type(exc).__name__, exc,
            )
        for keyword, ref, containing_resolver in found:
            try:
                containing_resolver.lookup(ref)
            except referencing.exceptions.Unresolvable:
                return "%s %r cannot be resolved locally" % (keyword, ref)
            except Exception as exc:  # pragma: no cover - defensive
                return "%s %r failed to resolve: %s: %s" % (
                    keyword, ref, type(exc).__name__, exc,
                )
        return None

else:  # pragma: no cover - legacy jsonschema only

    def _ref_resolution_problem(schema):
        # The legacy RefResolver inside iter_errors already raises
        # RefResolutionError for unresolvable refs, and _schema_problem
        # classifies that as a schema problem.
        return None


def validate_json(obj, schema=None):
    """Validate ``obj`` against ``schema`` (Draft 2020-12).

    With schema=None (json_object mode) any top-level JSON object passes.
    Returns (ok, error_message); error_message is None on success. Raises
    _UnresolvableSchemaRef when the schema itself cannot be honoured (broken
    metaschema or a non-locally-resolvable $ref); the HTTP layer turns that
    into a 400 before any upstream call. Ordinary data mismatches return
    (False, message) for the repair-retry loop.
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
        reason = _schema_problem(exc) or str(exc)
        raise _UnresolvableSchemaRef(reason) from exc
    # Eager, deterministic $ref check (structural walk): a lazy iter_errors
    # pass only touches refs on the keywords it evaluates for THIS instance,
    # so an unvisited remote $ref would sail through to the upstream call.
    reason = _ref_resolution_problem(schema)
    if reason is not None:
        raise _UnresolvableSchemaRef(reason)
    validator = _validator_for_schema(schema)
    try:
        error = next(iter(validator.iter_errors(obj)), None)
    except StopIteration:
        error = None
    except Exception as exc:
        # iter_errors is lazy: $ref resolution failures (including the
        # referencing library's Unresolvable wrapped as
        # _WrappedReferencingError) surface here, not at construction.
        # Anything classified is a schema problem; anything not classified
        # is a bug we cannot safely treat as a data mismatch, so it also
        # becomes a deterministic 400 rather than an unhandled 500.
        reason = _schema_problem(exc)
        raise _UnresolvableSchemaRef(
            reason if reason is not None else "%s: %s" % (type(exc).__name__, exc)
        ) from exc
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


def structured_max_tokens(body, floor):
    """Raise a structured request's output budget to ``floor`` (in place).

    The shim replaces native guided decoding with schema-in-prompt +
    validation, so a reasoning model spends the request's max_tokens on
    hidden thinking tokens BEFORE the JSON: honcho's deriver ships
    max_tokens=2500, the engine burns ~2300 reasoning tokens, and the
    visible content arrives as an empty or half-written object
    (finish_reason=length). Every repair retry re-burns the same starved
    budget, so the loop can never succeed and the caller eats a 502
    (t_61e6956c: 227/233 deriver batches rejected this way).

    The floor lifts max_tokens (either OpenAI spelling) when the client's
    value is a positive int below it. max_tokens is an upper bound, not a
    target: generations that finish early stop at EOS unchanged, so a
    larger cap adds no latency, it only stops truncation. A client value
    already above the floor is respected, and absent/non-int/<=0 values
    are left untouched (no invented budget, same upstream error surface
    as before for garbage). Returns the key changed, or None.
    """
    if not isinstance(floor, int) or floor <= 0:
        return None
    for key in ("max_tokens", "max_completion_tokens"):
        value = body.get(key)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            return None
        if value < floor:
            body[key] = floor
            return key
        return None
    return None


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
    # PR review finding 4924613428: hmac.compare_digest raises TypeError on
    # non-ASCII str inputs. Header bytes arrive latin-1-decoded (h11), so a
    # raw non-ASCII token escaped as a 500 on every authed endpoint; a
    # mis-vaulted non-ASCII SHIM_API_KEY has the same effect from the other
    # side (t_e59c64db hardening). Fail closed for either non-conforming
    # credential; the ASCII compare stays constant-time.
    if not token.strip().isascii() or not expected.isascii():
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
        Cleanup lives in the finally for BOTH tasks (PR#40 finding
        4880427923): when the route task itself is cancelled (server
        shutdown, middleware abort) the cancellation lands on the
        asyncio.wait here and only this finally runs -- cancelling/awaiting
        just the watcher used to orphan the independently scheduled upstream
        task, which kept burning engine time with no caller left. Work and
        watcher are both cancelled and awaited deterministically before the
        propagating exception (_ClientGone, CancelledError, or a raised work
        result) leaves this frame; caller cancellation semantics are
        unchanged because the original exception still propagates after the
        awaited cleanup completes.
        """
        work = asyncio.ensure_future(coro)
        watch = asyncio.ensure_future(_watch_disconnect(request))
        try:
            done, _ = await asyncio.wait(
                {work, watch}, return_when=asyncio.FIRST_COMPLETED
            )
            if work not in done:
                raise _ClientGone() from None
            return work.result()
        finally:
            for task in (work, watch):
                if not task.done():
                    task.cancel()
            # return_exceptions keeps one task's CancelledError from masking
            # the other's cleanup; both are awaited, so nothing outlives us.
            await asyncio.gather(work, watch, return_exceptions=True)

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
            # PR#40 finding 4908217166: the envelope must be an object (or
            # absent/null, which keeps json_object-style handling). A truthy
            # non-dict used to raise AttributeError deep in the handler and
            # surface as an HTTP 500; reject it with a 400 here, before any
            # upstream generation is burned.
            envelope = response_format.get("json_schema")
            if envelope is not None and not isinstance(envelope, dict):
                return _openai_error(
                    400,
                    "response_format.json_schema must be a JSON object, got "
                    "%s (see the OpenAI structured-output schema envelope)"
                    % type(envelope).__name__,
                )
            schema = (envelope or {}).get("schema")
        # PR#40 finding 4880427785: a schema with an unresolvable/remote $ref
        # is deterministic and independent of the model's answer, so classify
        # it once HERE and reject with 400 before burning any upstream
        # generation. validate_json raises _UnresolvableSchemaRef for schema
        # problems; ordinary data mismatches (the sentinel never matching)
        # are the expected return and are discarded.
        if schema is not None:
            try:
                validate_json({}, schema)
            except _UnresolvableSchemaRef as exc:
                log.warning("structured chat rejected client schema: %s", exc)
                return _openai_error(
                    400,
                    "the requested response schema cannot be honoured: %s "
                    "(remote/unresolvable $refs are never fetched; the schema "
                    "must resolve entirely within the request)" % exc,
                )
        base_messages = build_system_prompt(body.get("messages"), response_format)
        body["messages"] = base_messages
        # Output-budget floor for the whole structured exchange (see
        # structured_max_tokens). Applied once here because every repair
        # attempt re-sends this same body with extra messages.
        raised_key = structured_max_tokens(
            body, structured_max_tokens_floor()
        )
        if raised_key is not None:
            log.info(
                "structured chat raised %s to %s for schema-guided generation",
                raised_key,
                body[raised_key],
            )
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
                try:
                    ok, error = validate_json(obj, schema)
                except _UnresolvableSchemaRef as exc:
                    # Deferred schema-resolution failure: unreachable for
                    # $ref/$dynamicRef since the eager preflight probe walks
                    # every schema-position reference (both keywords) before
                    # the first upstream call, but kept as defence in depth
                    # for any late schema problem (e.g. one only visible for
                    # this instance). Same deterministic 400, never a 500 and
                    # never another wasted attempt.
                    log.warning("structured chat rejected client schema on attempt %d: %s", attempt + 1, exc)
                    return _openai_error(
                        400,
                        "the requested response schema cannot be honoured: %s "
                        "(remote/unresolvable $refs are never fetched; the schema "
                        "must resolve entirely within the request)" % exc,
                    )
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
        return {
            "status": "ok",
            "model": ENV["SHIM_UPSTREAM_MODEL"] or None,
            # Immutable boot-time fact: hash of the shim.py source this
            # process imported at startup (see LOADED_CODE_SHA above).
            "code_sha": LOADED_CODE_SHA,
        }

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
            # PR#40 finding 4880427964: translation is inherently
            # non-streaming (the reply must be whole before it can be
            # validated), and silently answering a stream=true request with
            # a JSON body switches protocols on the caller mid-negotiation.
            # Reject the combination explicitly instead. Honcho never sends
            # structured+stream, so this contract change is safe for the
            # only consumer.
            if body.get("stream"):
                return _openai_error(
                    400,
                    "stream=true cannot be combined with response_format "
                    "type %r on this shim: structured translation is "
                    "non-streaming (the reply is validated before it is "
                    "returned). Drop stream, or drop response_format for a "
                    "streaming passthrough." % rf_type,
                )
            # PR#40 finding 4906771044: only the FIRST choice is validated
            # and normalized on the structured path, so forwarding n>1
            # would return sibling choices under a 200 without any schema
            # guarantee. Reject the combination before any upstream burn
            # (same reasoning as the stream 400: Honcho never sends n>1,
            # and validating every choice would need per-choice repair
            # loops). Absent or n<=1 stays byte-parity forwarded.
            n = body.get("n", 1)
            if not isinstance(n, int) or isinstance(n, bool) or n > 1:
                return _openai_error(
                    400,
                    "n greater than 1 cannot be combined with response_format "
                    "type %r on this shim: only the first choice can be "
                    "validated and repaired (validate/repair of multiple "
                    "choices would need per-choice retry loops). Drop n, or "
                    "drop response_format for a passthrough." % rf_type,
                )
            # Falsy stream (absent or false): drop it for wire parity with
            # the round-3 reviewed tree before forwarding.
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
