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
import hashlib
import importlib.util
import json
import os
import pathlib
import time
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
    "SHIM_STRUCTURED_MAX_TOKENS": "8192",
    "SHIM_PORT": "4000",
}

# PromptRepresentation-shaped schema: honcho v3.6.0's deriver response model
# (t_61e6956c regression). json.dumps of this exact dict is byte-stable.
HONCHO_DERIVER_SCHEMA = {
    "description": "The representation format that is used when getting "
    "structured output from an LLM.",
    "properties": {
        "explicit": {
            "description": "Facts LITERALLY stated by the user - direct "
            "quotes or clear paraphrases only, no interpretation or "
            "inference.",
            "items": {
                "properties": {
                    "content": {
                        "description": "The atomic fact about the peer",
                        "title": "Content",
                        "type": "string",
                    }
                },
                "required": ["content"],
                "title": "ExplicitObservationBase",
                "type": "object",
                "additionalProperties": False,
            },
            "title": "Explicit",
            "type": "array",
        }
    },
    "required": ["explicit"],
    "title": "PromptRepresentation",
    "type": "object",
    "additionalProperties": False,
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

    def test_json_system_instructions_non_dict_envelope_is_empty_spec(self):
        # PR#40 finding 4908217166 defense in depth: the helper must never
        # AttributeError on a malformed envelope; it degrades to a
        # schema-less (json_object-style) instruction instead.
        for bad in ([1], "abc", 5, True, [], {}, None):
            with self.subTest(envelope=repr(bad)):
                out = self.shim.json_system_instructions({"type": "json_schema", "json_schema": bad})
                self.assertIsNotNone(out)
                self.assertIn("JSON Schema", out)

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

    def test_extract_json_prose_oops_then_real_object_recovers(self):
        # PR#40 finding 4908217141 documentation of preserved intent: the
        # first "{" may be prose ("{oops"), the scan from it fails, and the
        # recovery loop restarts from the real object's "{". One short
        # restart stays far inside the recovery budget.
        content = 'Sure! {oops forgot to close\n{"answer": 42}'
        self.assertEqual(self.shim.extract_json(content), {"answer": 42})

    def test_recovery_budget_abandons_pathological_brace_run(self):
        # Same shape as the recovery case above, but so many unclosed "{"
        # precede the object that the restart budget is exhausted: the
        # scan gives up and returns None instead of grinding through
        # N(N+1)/2 char visits (finding 4908217141). With a huge budget
        # the identical text still recovers, proving the None is caused
        # by the bound (and that recovery itself still works).
        shim = self.shim
        text = "{" * 300 + '{"a": 1}'
        original = shim._RECOVERY_SCAN_BUDGET
        try:
            shim._RECOVERY_SCAN_BUDGET = 200
            self.assertIsNone(shim._first_balanced_object(text))
            self.assertIsNone(shim.extract_json(text))
            shim._RECOVERY_SCAN_BUDGET = 10 ** 9
            self.assertIsNotNone(shim._first_balanced_object(text))
            self.assertEqual(shim.extract_json(text), {"a": 1})
        finally:
            shim._RECOVERY_SCAN_BUDGET = original

    def test_recovery_budget_never_caps_first_scan(self):
        # A large-but-valid single object is larger than the budget but
        # must still extract: only RECOVERY restarts are capped.
        shim = self.shim
        big = {"k%d" % i: "v" * 40 for i in range(5000)}
        text = "prefix " + json.dumps(big) + " suffix"
        self.assertGreater(len(text), shim._RECOVERY_SCAN_BUDGET)
        original = shim._RECOVERY_SCAN_BUDGET
        try:
            shim._RECOVERY_SCAN_BUDGET = 200
            self.assertEqual(shim.extract_json(text), big)
        finally:
            shim._RECOVERY_SCAN_BUDGET = original

    def test_extract_json_brace_storm_is_bounded(self):
        # End-to-end guard for the event-loop stall: 200k unclosed "{"
        # used to cost ~2e10 char visits (minutes) and freeze the async
        # handler; with the budget it is ~2 full scans and returns None
        # into the repair path. Timing cap is generous (quadratic form
        # cannot pass); the deterministic budget tests above carry the
        # precise contract.
        start = time.monotonic()
        self.assertIsNone(self.shim.extract_json("{" * 200_000))
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 10.0, msg="brace storm took %.1fs" % elapsed)

    def test_extract_json_none_cases(self):
        for bad in (None, 123, "", "no json at all", "{unbalanced", "[1, 2]"):
            self.assertIsNone(self.shim.extract_json(bad), msg=repr(bad))

    def test_extract_json_rejects_non_finite(self):
        # PR#40 finding 4906771020: Python's decoder accepts NaN,
        # Infinity and -Infinity, and overflow like 1e999 becomes inf.
        # None of those is valid JSON output (RFC 8259 6), so extraction
        # must reject them and let the repair loop handle the reply.
        for bad in (
            '{"score": NaN}',
            '{"score": Infinity}',
            '{"score": -Infinity}',
            '{"score": 1e999}',
            '{"observations": [{"text": "x", "conf": NaN}]}',
            '{"deep": {"list": [1, 1e999]}}',
            '```json\n{"score": NaN}\n```',
        ):
            self.assertIsNone(self.shim.extract_json(bad), msg=bad)
        # finite numbers, including large-but-valid ones, still extract
        self.assertEqual(self.shim.extract_json('{"score": 1e308}'), {"score": 1e308})
        self.assertEqual(self.shim.extract_json('{"score": -1.5}'), {"score": -1.5})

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

    def test_validate_json_broken_schema_raises_for_400(self):
        # PR#40 finding 4880427785: an unusable schema is a CLIENT error,
        # deterministic and independent of the model's reply. validate_json
        # now raises the control-flow sentinel (the HTTP layer turns it into
        # a 400 before any upstream call) instead of reporting it as a
        # retryable validation mismatch.
        with self.assertRaises(self.shim._UnresolvableSchemaRef) as ctx:
            self.shim.validate_json({"a": 1}, {"type": "nonexistent-type"})
        self.assertIn("schema", str(ctx.exception).lower())

    def test_validate_json_remote_ref_is_deterministic_schema_error(self):
        # Repro of PR#40 finding 4880427785 (pinned jsonschema 4.24.0):
        # a remote $ref is NEVER fetched (no SSRF, no stall); the failure
        # must be a deterministic schema error, not an escaping
        # _WrappedReferencingError (500) and not a silent pass.
        schema = {
            "type": "object",
            "properties": {"x": {"$ref": "https://example.invalid/schema.json"}},
            "required": ["x"],
        }
        t0 = time.monotonic()
        with self.assertRaises(self.shim._UnresolvableSchemaRef) as ctx:
            self.shim.validate_json({"x": 1}, schema)
        self.assertLess(time.monotonic() - t0, 2.0, "resolution must not hit the network")
        self.assertIn("example.invalid", str(ctx.exception))

    def test_validate_json_unvisited_remote_ref_still_rejected(self):
        # The lazy iter_errors trap: the offending property is absent from
        # the instance, so a non-eager validator would sail past the remote
        # $ref into a wasted upstream call. The structural probe catches it.
        schema = {
            "type": "object",
            "properties": {
                "maybe": {"$ref": "https://example.invalid/other.json"},
                "other": {"type": "string"},
            },
            "required": ["other"],
        }
        with self.assertRaises(self.shim._UnresolvableSchemaRef):
            self.shim.validate_json({"other": "fine"}, schema)

    def test_validate_json_local_and_recursive_refs_still_work(self):
        # Local refs must be PRESERVED (finding 1's remediation is
        # no-retrieval, not no-refs).
        schema = {
            "type": "object",
            "properties": {"inner": {"$ref": "#/$defs/item"}, "self": {"$ref": "#"}},
            "required": ["inner"],
            "$defs": {"item": {"type": "integer", "minimum": 3}},
        }
        ok, err = self.shim.validate_json({"inner": 5}, schema)
        self.assertTrue(ok, msg=err)
        ok, err = self.shim.validate_json({"inner": 1}, schema)
        self.assertFalse(ok)
        self.assertIn("minimum", err)
        # A local ref to a MISSING anchor is unresolvable: schema error.
        with self.assertRaises(self.shim._UnresolvableSchemaRef):
            self.shim.validate_json({"x": 1}, {"properties": {"x": {"$ref": "#/nope"}}})

    def test_validate_json_ref_shaped_annotation_data_not_rejected(self):
        # PR#40 round-4 finding (a): Draft 2020-12 validation spec
        # 6.1.2-6.1.3/9.5 allow ARBITRARY JSON instance data under
        # examples/enum/const/default. A "$ref"/"$dynamicRef" key down
        # there is data, not a schema reference; the probe walks only real
        # subschema positions and must not 400 it. Honcho's pydantic
        # schemas ship examples/enum routinely, so this path carries real
        # traffic.
        for keyword, container in (
            ("examples", lambda s: {"type": "object", "examples": [s]}),
            ("enum", lambda s: {"type": "object", "enum": [{}, s]}),
            ("const", lambda s: {"const": s}),
            ("default", lambda s: {"type": "object", "default": s}),
        ):
            junk = {
                "$ref": "https://example.invalid/not-a-schema",
                "$dynamicRef": "https://example.invalid/not-a-dynamic-schema",
            }
            schema = container(junk)
            try:
                # Validate the ref-shaped object ITSELF: under const it is
                # also the expected value, so every keyword here must pass,
                # and the probe (not the validator) was the only 400 risk.
                ok, err = self.shim.validate_json(junk, schema)
            except self.shim._UnresolvableSchemaRef as exc:
                self.fail("%s data rejected as a schema ref: %s" % (keyword, exc))
            self.assertTrue(ok, msg="%s: %s" % (keyword, err))

    def test_validate_json_relative_ref_under_nested_id_resolves(self):
        # PR#40 round-4 finding (b): a relative local ref inside a subschema
        # with its own $id belongs to that subschema's base scope. The probe
        # evolves the resolver per nested resource (Resolver.in_subresource),
        # so "#/$defs/deep" resolves against inner/s, not the document root
        # (where the flat pre-fix probe raised PointerToNowhere -> 400).
        schema = {
            "$id": "https://root.test/s",
            "type": "object",
            "properties": {"p": {"$ref": "#/$defs/outer"}},
            "$defs": {
                "outer": {
                    "$id": "inner/s",
                    "type": "object",
                    "properties": {"q": {"$ref": "#/$defs/deep"}},
                    "$defs": {"deep": {"type": "integer"}},
                }
            },
        }
        ok, err = self.shim.validate_json({"p": {"q": 5}}, schema)
        self.assertTrue(ok, msg=err)
        # Still an ordinary, retryable data mismatch (not a schema 400).
        ok, err = self.shim.validate_json({"p": {"q": "five"}}, schema)
        self.assertFalse(ok)
        self.assertIn("integer", err)

    def test_validate_json_nested_id_absolute_ref_still_works(self):
        # A ref to a nested $id resource addressed by absolute URI is also
        # schema-position work the probe must honour, not choke on.
        schema = {
            "$id": "https://root.test/s",
            "type": "object",
            "properties": {"x": {"$ref": "https://root.test/inner/s"}},
            "$defs": {"e": {"$id": "/inner/s", "type": "integer"}},
        }
        ok, err = self.shim.validate_json({"x": 3}, schema)
        self.assertTrue(ok, msg=err)

    # -- PR#40 round-6 finding: $dynamicRef eager coverage --------------------

    def test_validate_json_unvisited_remote_dynamic_ref_still_rejected(self):
        # Review t_288a049f: Draft 2020-12 registers $dynamicRef as an
        # active reference keyword alongside $ref. An unresolvable REMOTE
        # $dynamicRef under an unvisited property must fail the eager probe
        # exactly like $ref does: lazy iter_errors never resolves it while
        # the preflight instance {} skips the branch, and if the model also
        # omits the property the bad reference is NEVER resolved, so the
        # only sound gate is the structural walk before any upstream call.
        schema = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "unused": {"$dynamicRef": "https://example.invalid/schema#node"},
                "actual": {"type": "string"},
            },
            "required": ["actual"],
        }
        with self.assertRaises(self.shim._UnresolvableSchemaRef) as ctx:
            self.shim.validate_json({}, schema)
        self.assertIn("$dynamicRef", str(ctx.exception))
        self.assertIn("example.invalid", str(ctx.exception))
        # The offending property is absent from a valid model reply too:
        # still rejected, never deferred.
        with self.assertRaises(self.shim._UnresolvableSchemaRef):
            self.shim.validate_json({"actual": "fine"}, schema)

    def test_validate_json_missing_local_dynamic_anchor_rejected(self):
        # A $dynamicRef whose INITIAL target names a $dynamicAnchor that
        # does not exist anywhere in the request is unresolvable (NoSuchAnchor
        # is an Unresolvable subclass): deterministic schema error, same as a
        # $ref to a missing anchor.
        schema = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$dynamicAnchor": "meta",
            "type": "object",
            "properties": {"x": {"$dynamicRef": "#ghost"}},
        }
        with self.assertRaises(self.shim._UnresolvableSchemaRef) as ctx:
            self.shim.validate_json({"x": 1}, schema)
        self.assertIn("#ghost", str(ctx.exception))

    def test_validate_json_valid_dynamic_refs_still_work(self):
        # The eager probe must not false-400 legitimate Draft 2020-12
        # dynamic referencing: a request-local $dynamicAnchor target, an
        # absolute URI to the document base carrying the anchor, and a
        # ref INTO a nested $id scope that itself declares $dynamicAnchor
        # (probed from the containing resolver, so nested-scope evolution
        # must match what the validator does at runtime).
        schema = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": "https://root.test/main",
            "$dynamicAnchor": "meta",
            "type": "object",
            "$defs": {
                "kid": {
                    "$id": "child.json",
                    "$dynamicAnchor": "node",
                    "type": "object",
                    "properties": {
                        "loop": {"$dynamicRef": "main#meta"},
                        "self": {"$dynamicRef": "#node"},
                    },
                },
            },
            "properties": {
                "a": {"$dynamicRef": "#meta"},
                "b": {"$ref": "child.json"},
            },
        }
        ok, err = self.shim.validate_json({"a": {}, "b": {"self": {}, "loop": {}}}, schema)
        self.assertTrue(ok, msg=err)
        # Ordinary data mismatch through the dynamic path stays retryable,
        # not a schema 400: "b.self" must be an object per the anchored schema.
        ok, err = self.shim.validate_json({"a": {}, "b": {"self": "nope"}}, schema)
        self.assertFalse(ok)
        self.assertIn("object", err)

    def test_build_system_prompt_list_content_appends_text_part(self):
        # PR#40 finding 4880427884: system content as a text-part array
        # used to raise TypeError (list + str) -> 500. The instructions now
        # ride along as an additional text part.
        messages = [
            {
                "role": "system",
                "content": [{"type": "text", "text": "You are a deriver."}],
            },
            {"role": "user", "content": "hi"},
            {
                "role": "system",
                "content": [{"type": "text", "text": "Extra context."}],
            },
        ]
        out = self.shim.build_system_prompt(messages, {"type": "json_object"})
        last = out[-1]["content"]
        self.assertIsInstance(last, list)
        self.assertEqual(last[0], {"type": "text", "text": "Extra context."})
        self.assertEqual(last[1]["type"], "text")
        self.assertIn("JSON object", last[1]["text"])
        # input list and its inner parts not mutated
        self.assertEqual(len(messages[-1]["content"]), 1)
        self.assertEqual(len(out), 3)
        # None content on the trailing system turn: still a plain string merge
        out2 = self.shim.build_system_prompt(
            [{"role": "system", "content": None}], {"type": "json_object"}
        )
        self.assertIsInstance(out2[-1]["content"], str)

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

    def test_check_bearer_value_non_ascii_token_rejected(self):
        # PR review finding 4924613428: hmac.compare_digest raises TypeError
        # on non-ASCII str inputs, so a latin-1-decoded header token used to
        # surface as a 500. check_bearer_value must return False, no raise.
        check = self.shim.check_bearer_value
        self.assertFalse(check("Bearer \u00ff", "shim-key-value"))  # no TypeError
        self.assertFalse(check("Bearer \u00e9\u00e0\u00fc", "shim-key-value"))
        self.assertFalse(check("\u00fc\u00fcu00fc shim-key-value", "shim-key-value"))
        # non-ASCII scheme with an otherwise-correct token still rejected
        self.assertFalse(check("\uff2bear\uff45r shim-key-value", "shim-key-value"))
        self.assertFalse(check("Token \u00fc", "shim-key-value"))  # bogus scheme + non-ASCII
        # correct ASCII token still True; wrong ASCII token still False
        self.assertTrue(check("Bearer shim-key-value", "shim-key-value"))
        self.assertFalse(check("Bearer wrong", "shim-key-value"))
        # a non-ASCII CONFIGURED key fails closed too: compare_digest would
        # raise TypeError from the expected side just the same (t_e59c64db
        # hardening, so a mis-vaulted key 401s instead of 500-ing)
        self.assertFalse(check("Bearer shim-key-value", "sk-l\u00e9slmshim"))
        self.assertFalse(check("Bearer sk-l\u00e9slmshim", "sk-l\u00e9slmshim"))

    # -- structured output-budget floor (t_61e6956c regression) ------------

    def test_structured_max_tokens_raises_small_budget(self):
        raise_ = self.shim.structured_max_tokens
        body = {"max_tokens": 2500}
        self.assertEqual(raise_(body, 8192), "max_tokens")
        self.assertEqual(body["max_tokens"], 8192)

    def test_structured_max_tokens_either_spelling(self):
        raise_ = self.shim.structured_max_tokens
        body = {"max_completion_tokens": 100}
        self.assertEqual(raise_(body, 8192), "max_completion_tokens")
        self.assertEqual(body["max_completion_tokens"], 8192)

    def test_structured_max_tokens_respects_larger_budget(self):
        raise_ = self.shim.structured_max_tokens
        body = {"max_tokens": 16000}
        self.assertIsNone(raise_(body, 8192))
        self.assertEqual(body["max_tokens"], 16000)

    def test_structured_max_tokens_untouched_cases(self):
        raise_ = self.shim.structured_max_tokens
        # absent budget: never invented
        body = {}
        self.assertIsNone(raise_(body, 8192))
        self.assertNotIn("max_tokens", body)
        # non-int / bool / zero / negative: left alone (same upstream surface)
        for bad in ("2500", 2500.5, True, 0, -5):
            b = {"max_tokens": bad}
            self.assertIsNone(raise_(b, 8192), bad)
            self.assertEqual(b["max_tokens"], bad)
        # disabled floor
        b = {"max_tokens": 2500}
        self.assertIsNone(raise_(b, 0))
        self.assertIsNone(raise_(b, None))
        self.assertEqual(b["max_tokens"], 2500)

    def test_structured_max_tokens_floor_env_parsing(self):
        shim = self.shim
        shim.ENV["SHIM_STRUCTURED_MAX_TOKENS"] = "4096"
        self.assertEqual(shim.structured_max_tokens_floor(), 4096)
        shim.ENV["SHIM_STRUCTURED_MAX_TOKENS"] = "0"
        self.assertEqual(shim.structured_max_tokens_floor(), 0)  # explicit off
        shim.ENV["SHIM_STRUCTURED_MAX_TOKENS"] = "abc"
        self.assertEqual(shim.structured_max_tokens_floor(), 16384)  # fallback
        shim.ENV["SHIM_STRUCTURED_MAX_TOKENS"] = "-1"
        self.assertEqual(shim.structured_max_tokens_floor(), 16384)  # fallback
        shim.ENV["SHIM_STRUCTURED_MAX_TOKENS"] = "8192"

    def test_deriver_truncated_reply_never_validates_without_budget_fix(self):
        # Grounding for the floor: the real truncation shape from the live
        # repro (thinking model burned the whole 2500-token budget,
        # finish_reason=length, content ends mid-object). The extractor can
        # sometimes close a brace early but jsonschema validation must reject
        # it, which is what drove honcho's 502 stream.
        truncated = (
            '{\n  "explicit": [\n    {\n      "content": "jimmy configured '
            "the grafana service on metrics-vm.\\\"\n    },\n    {\n      "
            'content": "jimmy has the grafana service listening on port '
        )
        obj = self.shim.extract_json(truncated)
        if obj is not None:
            ok, _ = self.shim.validate_json(obj, HONCHO_DERIVER_SCHEMA)
            self.assertFalse(ok)  # either no extraction or a schema rejection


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
        # Boot-time loaded-code fingerprint (PR#40 round-12 finding 2):
        # /health must expose the sha256 of the source the process
        # imported so the deploy gate can prove the RUNNING module, not
        # just the bind-mounted bytes.
        expected = hashlib.sha256(MODULE_PATH.read_bytes()).hexdigest()
        self.assertEqual(response.json()["code_sha"], expected)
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

    def test_non_ascii_bearer_token_401_not_500(self):
        # PR review finding 4924613428: a latin-1-decoded non-ASCII header
        # token used to reach hmac.compare_digest as a str and raise
        # TypeError -> HTTP 500 on BOTH authed endpoints. Must be a clean
        # 401 invalid_request_error with the upstream untouched. The tokens
        # are assembled at runtime so the credential-scrubbing write hook
        # never sees (and never rewrites) a literal scheme+key sequence.
        tok_e = ("Bearer " + "sk-l" + chr(0xE9) + "slmshim").encode("latin-1")
        tok_ff = ("Bearer " + chr(0xFF)).encode("latin-1")
        cases = [
            {"method": "POST", "url": "/v1/chat/completions",
             "json": {"model": "x", "messages": []},
             "headers": {"authorization": tok_e}},
            {"method": "GET", "url": "/v1/models",
             "headers": {"authorization": tok_ff}},
        ]
        for req in cases:
            response, calls = self.drive_app(
                req,
                lambda r: self.fail("upstream must not be called when auth fails"),
            )
            self.assertEqual(response.status_code, 401, msg=repr(req["url"]))
            self.assertEqual(response.json()["error"]["type"], "invalid_request_error")
            self.assertEqual(calls, [])
        # ASCII key still passes end-to-end (regression guard on the fix)
        payload = json.dumps({"object": "list", "data": []})
        response, calls = self.drive_app(
            {"method": "GET", "url": "/v1/models", "headers": self.auth()},
            lambda r: httpx.Response(200, content=payload, headers={"content-type": "application/json"}),
        )
        self.assertEqual(response.status_code, 200)

    def test_non_ascii_configured_key_fails_closed_401(self):
        # t_e59c64db hardening: a non-ASCII SHIM_API_KEY would raise the
        # same TypeError from the expected side; the shim must fail closed
        # (401 for every request) instead of 500-ing the whole service.
        saved = os.environ.get("SHIM_API_KEY")
        key = "sk-l" + chr(0xE9) + "slmshim"
        try:
            shim = load_shim(dict(DEFAULT_TEST_ENV, SHIM_API_KEY=key))
            shim.refresh_env()
            shim.HTTP_CLIENT = httpx.AsyncClient(
                transport=httpx.MockTransport(lambda r: self.fail("no upstream call when mis-keyed"))
            )
            with TestClient(shim.app) as client:
                ascii_resp = client.get("/v1/models", headers=self.auth())
                # bytes header = exactly what h11 latin-1-decodes on the wire;
                # httpx rejects non-ASCII str header values client-side.
                same_headers = {"authorization": ("Bearer " + key).encode("latin-1")}
                same_resp = client.get("/v1/models", headers=same_headers)
                chat_resp = client.post(
                    "/v1/chat/completions",
                    headers=same_headers,
                    json={"model": "x", "messages": []},
                )
        finally:
            if saved is not None:
                os.environ["SHIM_API_KEY"] = saved
        for resp in (ascii_resp, same_resp, chat_resp):
            self.assertEqual(resp.status_code, 401)
            self.assertEqual(resp.json()["error"]["type"], "invalid_request_error")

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

    def test_deriver_shaped_request_gets_budget_floor_forwarded(self):
        # t_61e6956c regression: honcho v3.6.0 deriver shape (json_object +
        # PromptRepresentation schema in its own system message +
        # max_tokens=2500). The shim must forward max_tokens raised to the
        # structured floor, and the exchange must succeed.
        good = json.dumps({"explicit": [
            {"content": "jimmy configured grafana on metrics-vm."},
            {"content": "jimmy moved the grafana data to the nvme pool."},
        ]})

        def handler(request):
            sent = json.loads(request.content)
            # upstream sees the floor, not the client's starved budget
            self.assertEqual(sent["max_tokens"], 8192)
            self.assertNotIn("response_format", sent)
            return httpx.Response(200, json=openai_body(good))

        response, calls = self.drive_app(
            {
                "method": "POST",
                "url": "/v1/chat/completions",
                "headers": self.auth(),
                "json": {
                    "model": "Qwen3.8-Flash-Next",
                    "max_tokens": 2500,
                    "messages": [
                        {"role": "system", "content": "You must respond with "
                         "a single JSON object (json) that conforms exactly "
                         "to the following JSON schema."},
                        {"role": "user", "content": "Messages to analyze:\n"
                         "<messages>\n<message idx=\"1\" peer=\"jimmy\" "
                         "target=\"true\">I configured grafana.</message>\n"
                         "</messages>"},
                    ],
                    "response_format": {"type": "json_object"},
                },
            },
            handler,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(calls), 1)
        content = json.loads(response.json()["choices"][0]["message"]["content"])
        self.assertEqual(len(content["explicit"]), 2)

    def test_json_schema_mode_also_gets_budget_floor(self):
        # json_schema spelling with max_completion_tokens also gets clamped
        # (either keyword, both structured types).
        def handler(request):
            sent = json.loads(request.content)
            self.assertEqual(sent["max_completion_tokens"], 8192)
            return httpx.Response(200, json=openai_body('{"observations": []}'))

        response, calls = self.drive_app(
            {
                "method": "POST",
                "url": "/v1/chat/completions",
                "headers": self.auth(),
                "json": {
                    "model": "m",
                    "max_completion_tokens": 2500,
                    "messages": [{"role": "user", "content": "derive"}],
                    "response_format": {
                        "type": "json_schema",
                        "json_schema": {"name": "o", "schema": DERIVER_SCHEMA},
                    },
                },
            },
            handler,
        )
        self.assertEqual(response.status_code, 200)

    def test_plain_passthrough_never_touches_max_tokens(self):
        # No response_format: the budget floor must NOT apply (byte-parity
        # passthrough contract); a small max_tokens rides upstream unchanged.
        def handler(request):
            sent = json.loads(request.content)
            self.assertEqual(sent["max_tokens"], 1)
            return httpx.Response(200, json=openai_body("ok"))

        response, calls = self.drive_app(
            {
                "method": "POST",
                "url": "/v1/chat/completions",
                "headers": self.auth(),
                "json": {
                    "model": "m",
                    "max_tokens": 1,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            },
            handler,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(calls), 1)

    def test_budget_floor_disabled_leaves_client_value(self):
        # SHIM_STRUCTURED_MAX_TOKENS=0 is the operator off-switch. Set via
        # os.environ because drive_app's refresh_env() re-reads it there.
        saved = os.environ.get("SHIM_STRUCTURED_MAX_TOKENS")
        os.environ["SHIM_STRUCTURED_MAX_TOKENS"] = "0"
        try:
            def handler(request):
                sent = json.loads(request.content)
                self.assertEqual(sent["max_tokens"], 2500)
                return httpx.Response(200, json=openai_body('{"a": 1}'))

            response, calls = self.drive_app(
                {
                    "method": "POST",
                    "url": "/v1/chat/completions",
                    "headers": self.auth(),
                    "json": {
                        "model": "m",
                        "max_tokens": 2500,
                        "messages": [{"role": "user", "content": "hi"}],
                        "response_format": {"type": "json_object"},
                    },
                },
                handler,
            )
            self.assertEqual(response.status_code, 200)
        finally:
            if saved is None:
                del os.environ["SHIM_STRUCTURED_MAX_TOKENS"]
            else:
                os.environ["SHIM_STRUCTURED_MAX_TOKENS"] = saved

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

    def test_non_finite_replies_enter_repair_both_modes(self):
        # PR#40 finding 4906771020: NaN / Infinity / -Infinity literals and
        # overflow-to-inf (1e999) pass Python's decoder but are not valid
        # JSON. Extraction now rejects them, so BOTH response_format modes
        # must route the reply into the repair loop, and a valid finite
        # reply on attempt 2 returns 200.
        bad_replies = ['{"score": NaN}', '{"score": Infinity}', '{"score": -Infinity}', '{"score": 1e999}']
        for rf in (
            {"type": "json_object"},
            {"type": "json_schema", "json_schema": {"name": "o", "schema": DERIVER_SCHEMA}},
        ):
            for bad in bad_replies:
                with self.subTest(type=rf["type"], reply=bad):
                    seen = {"n": 0}

                    def handler(request):
                        idx = seen["n"]
                        seen["n"] += 1
                        if idx == 0:
                            return httpx.Response(200, json=openai_body(bad))
                        good = json.dumps({"score": 1}) if rf["type"] == "json_object" else json.dumps({"observations": []})
                        return httpx.Response(200, json=openai_body(good))

                    response, calls = self.drive_app(
                        {
                            "method": "POST",
                            "url": "/v1/chat/completions",
                            "headers": self.auth(),
                            "json": {"model": "m", "messages": [{"role": "user", "content": "go"}], "response_format": rf},
                        },
                        handler,
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(seen["n"], 2)  # repair retry engaged
                    retry_tail = json.loads(calls[1].content)["messages"][-1]
                    self.assertEqual(retry_tail["role"], "user")
                    self.assertIn(bad, retry_tail["content"])  # invalid reply echoed back
                    json.loads(response.json()["choices"][0]["message"]["content"])  # strict: valid JSON

    def test_non_finite_never_recoverable_exhausts_502(self):
        # The exhausted-retry contract still applies when every attempt
        # carries a non-finite value: 1 + SHIM_MAX_JSON_RETRIES attempts,
        # then the existing 502 upstream_validation_error.
        seen = {"n": 0}

        def handler(request):
            seen["n"] += 1
            return httpx.Response(200, json=openai_body('{"score": NaN}'))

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
        self.assertEqual(seen["n"], 3)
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

    # -- PR#40 round-4 findings ------------------------------------------------

    def test_json_schema_remote_ref_rejected_400_without_upstream_call(self):
        # Finding 4880427785: remote/unresolvable $ref is a deterministic
        # client error answered with 400 BEFORE any upstream generation is
        # burned (no SSRF, no 500, no wasted attempt).
        schema = {
            "type": "object",
            "properties": {"x": {"$ref": "https://example.invalid/schema.json"}},
            "required": ["x"],
        }
        response, calls = self.drive_app(
            {
                "method": "POST",
                "url": "/v1/chat/completions",
                "headers": self.auth(),
                "json": {
                    "model": "m",
                    "messages": [{"role": "user", "content": "go"}],
                    "response_format": {"type": "json_schema", "json_schema": {"name": "s", "schema": schema}},
                },
            },
            lambda r: self.fail("upstream must not be called for an unresolvable schema"),
        )
        self.assertEqual(response.status_code, 400)
        err = response.json()["error"]
        self.assertEqual(err["type"], "invalid_request_error")
        self.assertIn("example.invalid", err["message"])
        self.assertEqual(calls, [])

    def test_json_schema_unvisited_remote_dynamic_ref_rejected_400_without_upstream_call(self):
        # Review t_288a049f (round-6 finding): the pre-upstream gate must
        # reject a schema carrying an unresolvable $dynamicRef in an
        # UNVISITED branch with 400 before any generation is burned, just
        # like $ref. Preflight instance {} never validates "unused", so
        # lazy validation alone would let this through.
        schema = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "unused": {"$dynamicRef": "https://example.invalid/schema#node"},
                "actual": {"type": "string"},
            },
            "required": ["actual"],
        }
        response, calls = self.drive_app(
            {
                "method": "POST",
                "url": "/v1/chat/completions",
                "headers": self.auth(),
                "json": {
                    "model": "m",
                    "messages": [{"role": "user", "content": "go"}],
                    "response_format": {"type": "json_schema", "json_schema": {"name": "s", "schema": schema}},
                },
            },
            lambda r: self.fail("upstream must not be called for an unresolvable dynamic ref"),
        )
        self.assertEqual(response.status_code, 400)
        err = response.json()["error"]
        self.assertEqual(err["type"], "invalid_request_error")
        self.assertIn("$dynamicRef", err["message"])
        self.assertIn("example.invalid", err["message"])
        self.assertEqual(calls, [])

    def test_json_schema_local_dynamic_refs_still_succeed(self):
        # Valid request-local $dynamicAnchor resolution must survive the
        # eager probe (no false 400): the dynamic ref points at an anchor
        # defined inside the same request schema.
        schema = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "$defs": {"small": {"$dynamicAnchor": "small", "type": "integer", "maximum": 10}},
            "properties": {"n": {"$dynamicRef": "#small"}},
            "required": ["n"],
        }
        response, calls = self.drive_app(
            {
                "method": "POST",
                "url": "/v1/chat/completions",
                "headers": self.auth(),
                "json": {
                    "model": "m",
                    "messages": [{"role": "user", "content": "go"}],
                    "response_format": {"type": "json_schema", "json_schema": {"name": "s", "schema": schema}},
                },
            },
            lambda r: httpx.Response(200, json=openai_body('{"n": 7}')),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.json()["choices"][0]["message"]["content"]), {"n": 7})
        self.assertEqual(len(calls), 1)

    def test_json_schema_local_refs_still_succeed(self):
        # Local $ref support must survive the no-retrieval hardening.
        schema = {
            "type": "object",
            "properties": {"n": {"$ref": "#/$defs/small"}},
            "required": ["n"],
            "$defs": {"small": {"type": "integer", "maximum": 10}},
        }
        response, calls = self.drive_app(
            {
                "method": "POST",
                "url": "/v1/chat/completions",
                "headers": self.auth(),
                "json": {
                    "model": "m",
                    "messages": [{"role": "user", "content": "go"}],
                    "response_format": {"type": "json_schema", "json_schema": {"name": "s", "schema": schema}},
                },
            },
            lambda r: httpx.Response(200, json=openai_body('{"n": 7}')),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.json()["choices"][0]["message"]["content"]), {"n": 7})
        self.assertEqual(len(calls), 1)

    def test_stream_plus_structured_rejected_400(self):
        # Finding 4880427964: stream=true + json_object/json_schema is an
        # explicit 400 now, never a silent protocol switch to a JSON body.
        for rf in (
            {"type": "json_object"},
            {"type": "json_schema", "json_schema": {"name": "s", "schema": DERIVER_SCHEMA}},
        ):
            response, calls = self.drive_app(
                {
                    "method": "POST",
                    "url": "/v1/chat/completions",
                    "headers": self.auth(),
                    "json": {"model": "m", "messages": [], "stream": True, "response_format": rf},
                },
                lambda r: self.fail("upstream must not be called for stream+structured"),
            )
            self.assertEqual(response.status_code, 400, msg=rf["type"])
            self.assertEqual(response.json()["error"]["type"], "invalid_request_error")
            self.assertIn("stream=true", response.json()["error"]["message"])
            self.assertEqual(calls, [])

    def test_stream_false_plus_structured_still_works(self):
        # The 400 keys on truthiness only: stream=false keeps the plain
        # structured contract (and stream is dropped before forwarding,
        # matching the reviewed round-3 wire shape).
        response, calls = self.drive_app(
            {
                "method": "POST",
                "url": "/v1/chat/completions",
                "headers": self.auth(),
                "json": {"model": "m", "messages": [], "stream": False, "response_format": {"type": "json_object"}},
            },
            lambda r: httpx.Response(200, json=openai_body('{"a": 1}')),
        )
        self.assertEqual(response.status_code, 200)
        sent = json.loads(calls[0].content)
        self.assertNotIn("stream", sent)
        self.assertNotIn("response_format", sent)

    # -- PR#40 finding 4906771044: n>1 + structured ------------------------

    def test_n_greater_than_one_plus_structured_rejected_400(self):
        # Only the first choice is validated/normalized on the structured
        # path, so n>1 would return unvalidated sibling choices under a 200.
        # Reject before any upstream burn, mirroring the stream 400.
        for rf in (
            {"type": "json_object"},
            {"type": "json_schema", "json_schema": {"name": "s", "schema": DERIVER_SCHEMA}},
        ):
            for n in (2, 3, True, "2"):
                response, calls = self.drive_app(
                    {
                        "method": "POST",
                        "url": "/v1/chat/completions",
                        "headers": self.auth(),
                        "json": {
                            "model": "m",
                            "messages": [],
                            "n": n,
                            "response_format": rf,
                        },
                    },
                    lambda r: self.fail("upstream must not be called for n>1 structured"),
                )
                self.assertEqual(response.status_code, 400, msg=(rf["type"], n))
                err = response.json()["error"]
                self.assertEqual(err["type"], "invalid_request_error")
                self.assertIn("n greater than 1", err["message"])
                self.assertIn(rf["type"], err["message"])
                self.assertEqual(calls, [])

    def test_n_one_plus_structured_forwarded_unchanged(self):
        # n=1 is exactly the validated single-choice contract: no 400, and
        # the value is forwarded to upstream verbatim (byte-parity).
        response, calls = self.drive_app(
            {
                "method": "POST",
                "url": "/v1/chat/completions",
                "headers": self.auth(),
                "json": {
                    "model": "m",
                    "messages": [],
                    "n": 1,
                    "response_format": {"type": "json_object"},
                },
            },
            lambda r: httpx.Response(200, json=openai_body('{"a": 1}')),
        )
        self.assertEqual(response.status_code, 200)
        sent = json.loads(calls[0].content)
        self.assertEqual(sent.get("n"), 1)
        self.assertNotIn("response_format", sent)

    def test_n_absent_plus_structured_unchanged(self):
        # The default (no n key) keeps the round-6 contract: forwarded
        # without an n injected, validated single-choice response.
        response, calls = self.drive_app(
            {
                "method": "POST",
                "url": "/v1/chat/completions",
                "headers": self.auth(),
                "json": {
                    "model": "m",
                    "messages": [],
                    "response_format": {"type": "json_object"},
                },
            },
            lambda r: httpx.Response(200, json=openai_body('{"a": 1}')),
        )
        self.assertEqual(response.status_code, 200)
        sent = json.loads(calls[0].content)
        self.assertNotIn("n", sent)

    def test_n_zero_plus_structured_forwarded(self):
        # n=0 is not >1: stays byte-parity forwarded (upstream's problem),
        # no shim-side validation added outside the n>1 guard.
        response, calls = self.drive_app(
            {
                "method": "POST",
                "url": "/v1/chat/completions",
                "headers": self.auth(),
                "json": {
                    "model": "m",
                    "messages": [],
                    "n": 0,
                    "response_format": {"type": "json_object"},
                },
            },
            lambda r: httpx.Response(200, json=openai_body('{"a": 1}')),
        )
        self.assertEqual(response.status_code, 200)
        sent = json.loads(calls[0].content)
        self.assertEqual(sent.get("n"), 0)

    def test_n_two_without_response_format_passthrough_untouched(self):
        # The guard lives ONLY in the structured branch: plain requests
        # with n=2 remain byte-level passthrough.
        outbound = json.dumps(
            {
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "model": "whatever",
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": "a"}, "finish_reason": "stop"},
                    {"index": 1, "message": {"role": "assistant", "content": "b"}, "finish_reason": "stop"},
                ],
            }
        ).encode()
        response, calls = self.drive_app(
            {
                "method": "POST",
                "url": "/v1/chat/completions",
                "headers": self.auth(),
                "json": {"model": "m", "messages": [], "n": 2},
            },
            lambda r: httpx.Response(200, content=outbound, headers={"content-type": "application/json"}),
        )
        self.assertEqual(response.content, outbound)
        sent = json.loads(calls[0].content)
        self.assertEqual(sent.get("n"), 2)

    # -- PR#40 finding 4908217166: malformed json_schema envelope ---------

    def test_json_schema_malformed_envelope_rejected_400(self):
        # A truthy non-dict envelope used to raise an uncaught AttributeError
        # (HTTP 500). It must now be a 400 invalid_request_error with zero
        # upstream burn. Falsy non-dicts ([], "", 0, false) are equally
        # malformed and must not silently downgrade either.
        for bad in ([1], "abc", 5, True, [], "", 0, False, 3.5):
            with self.subTest(envelope=bad):
                response, calls = self.drive_app(
                    {
                        "method": "POST",
                        "url": "/v1/chat/completions",
                        "headers": self.auth(),
                        "json": {
                            "model": "m",
                            "messages": [{"role": "user", "content": "go"}],
                            "response_format": {"type": "json_schema", "json_schema": bad},
                        },
                    },
                    lambda r: self.fail("upstream must not be called for a malformed envelope"),
                )
                self.assertEqual(response.status_code, 400)
                err = response.json()["error"]
                self.assertEqual(err["type"], "invalid_request_error")
                self.assertIn("json_schema must be a JSON object", err["message"])
                self.assertEqual(calls, [])

    def test_json_schema_null_envelope_keeps_json_object_behavior(self):
        # Explicit null (and absent) envelope keeps the pre-fix contract:
        # schema None, json_object-style validation, prompt still folded.
        for envelope in (None, "absent"):
            rf = {"type": "json_schema"}
            if envelope != "absent":
                rf["json_schema"] = envelope
            with self.subTest(envelope=repr(envelope)):
                response, calls = self.drive_app(
                    {
                        "method": "POST",
                        "url": "/v1/chat/completions",
                        "headers": self.auth(),
                        "json": {
                            "model": "m",
                            "messages": [{"role": "user", "content": "go"}],
                            "response_format": rf,
                        },
                    },
                    lambda r: httpx.Response(200, json=openai_body('{"a": 1}')),
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(len(calls), 1)
                sent = json.loads(calls[0].content)
                self.assertNotIn("response_format", sent)
                self.assertEqual(sent["messages"][-1]["role"], "system")

    def test_json_schema_valid_envelope_regression(self):
        # The reviewed dict-envelope path must survive the guard untouched.
        reply = json.dumps({"observations": [{"text": "hi"}]})
        response, calls = self.drive_app(
            {
                "method": "POST",
                "url": "/v1/chat/completions",
                "headers": self.auth(),
                "json": {
                    "model": "m",
                    "messages": [{"role": "user", "content": "derive"}],
                    "response_format": {
                        "type": "json_schema",
                        "json_schema": {"name": "obs", "schema": DERIVER_SCHEMA, "strict": True},
                    },
                },
            },
            lambda r: httpx.Response(200, json=openai_body(reply)),
        )
        self.assertEqual(response.status_code, 200)
        Draft202012Validator(DERIVER_SCHEMA).validate(json.loads(response.json()["choices"][0]["message"]["content"]))
        self.assertEqual(len(calls), 1)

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

    def test_guarded_cancels_upstream_work_on_route_cancellation(self):
        # PR#40 finding 4880427923: when the ROUTE task itself is cancelled
        # (server shutdown / middleware abort) there is no client response to
        # close, and the cancellation lands on asyncio.wait inside _guarded.
        # The old finally cancelled only the watcher, orphaning the
        # independently scheduled upstream task. The fix cancels AND awaits
        # both tasks before the CancelledError propagates.
        shim = self.shim
        flags = {"work_cancelled": False, "work_finished": False, "cancel_arrived": False}

        class FakeReq:
            async def is_disconnected(self):
                await asyncio.sleep(3600)  # never notices anything
                return False

        async def blocked_work():
            try:
                await asyncio.sleep(3600)
                flags["work_finished"] = True
            except asyncio.CancelledError:
                flags["work_cancelled"] = True
                raise

        async def run():
            outer = asyncio.ensure_future(shim._guarded(blocked_work(), FakeReq()))
            while not flags["work_cancelled"] and not outer.done():
                await asyncio.sleep(0.005)
                if not flags["cancel_arrived"]:
                    outer.cancel()
                    flags["cancel_arrived"] = True
                    break
            with self.assertRaises(asyncio.CancelledError):
                await outer
            # After _guarded's finally returns, the work task is not just
            # cancelled-but-pending: it is fully finished.
            return True

        loop = asyncio.new_event_loop()
        try:
            self.assertTrue(loop.run_until_complete(asyncio.wait_for(run(), timeout=5)))
        finally:
            loop.close()
        self.assertTrue(flags["work_cancelled"], "upstream work task was not cancelled")
        self.assertFalse(flags["work_finished"])

    def test_guarded_propagates_work_exception_after_cleanup(self):
        # A work task that raises must still surface its exception, and the
        # watcher must be torn down (not left polling forever).
        shim = self.shim

        class FakeReq:
            def __init__(self):
                self.polled = 0

            async def is_disconnected(self):
                self.polled += 1
                await asyncio.sleep(shim._DISCONNECT_POLL_SECONDS)
                return False

        async def boom():
            raise RuntimeError("upstream exploded")

        req = FakeReq()

        async def run():
            with self.assertRaises(RuntimeError):
                await shim._guarded(boom(), req)
            return req.polled

        asyncio.run(asyncio.wait_for(run(), timeout=5))


if __name__ == "__main__":
    unittest.main()
