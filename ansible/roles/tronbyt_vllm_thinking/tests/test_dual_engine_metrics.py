"""Evaluate the actual poller queries locally with Prometheus promtool.

PROMTOOL=/path/to/promtool python3 -m unittest discover \
    -s ansible/roles/tronbyt_vllm_thinking/tests -p 'test_*.py'
"""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from jinja2 import Environment, StrictUndefined
import yaml

from test_thinking_poller import load_poller


ROLE = Path(__file__).resolve().parents[1]


class DualEngineMetricsTests(unittest.TestCase):
    def setUp(self):
        self.poller = load_poller()
        self.poller.ENV["PROMQL"] = ""
        self.poller.ENV["PROMQL_VALUE"] = ""
        self.promtool = os.environ.get("PROMTOOL", "promtool")
        self.poller.log.setLevel("ERROR")

    def evaluate(self, series, checks):
        with tempfile.TemporaryDirectory(prefix="tronbyt-thinking-") as directory:
            path = Path(directory) / "tests.yaml"
            path.write_text(yaml.safe_dump({
                "evaluation_interval": "5s",
                "tests": [{
                    "interval": "5s", "input_series": series,
                    "promql_expr_test": checks,
                }],
            }))
            result = subprocess.run(
                [self.promtool, "test", "rules", str(path)],
                text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout)

    def check(self, seconds, value=None, readout=False):
        return {
            "expr": self.poller.value_promql() if readout else self.poller.promql(),
            "eval_time": f"{seconds}s",
            "exp_samples": [] if value is None else [{"labels": "{}", "value": value}],
        }

    def test_equivalent_running_waiting_idle_sequences_and_completed_tokens(self):
        # Token counter stays flat during generation, jumps on completion.
        # The post-completion rate must not extend TensorFold's thinking state.
        expected = [None, 1, 1, 2, None, 1, None]
        for engine in ("vllm", "tensorfold"):
            with self.subTest(engine=engine):
                labels = '{model_name="qwen"}' if engine == "vllm" else ""
                self.evaluate([
                    {"series": f"{engine}:num_requests_running{labels}",
                     "values": "0 1 1 0 0 1 0"},
                    {"series": f"{engine}:num_requests_waiting{labels}",
                     "values": "0 0 0 2 0 0 0"},
                    {"series": f"{engine}:generation_tokens_total{labels}",
                     "values": "0 0 0 0 0 0 " + ("100" if engine == "tensorfold" else "0")},
                ], [self.check(i * 5, value) for i, value in enumerate(expected)]
                   + [self.check(30, 100 / 30 if engine == "tensorfold" else 0, readout=True)])

    def test_missing_engine_multiple_models_and_overlap(self):
        self.evaluate([
            {"series": 'vllm:num_requests_running{model_name="a"}', "values": "1+0x6"},
            {"series": 'vllm:num_requests_waiting{model_name="b"}', "values": "2+0x6"},
            {"series": "tensorfold:num_requests_running", "values": "3+0x6"},
            # Similar names and other engines are not activity.
            {"series": "tensorfold:num_requests_running_total", "values": "100+0x6"},
            {"series": "other:num_requests_waiting", "values": "100+0x6"},
            {"series": "vllm:generation_tokens_total", "values": "0+10x6"},
            {"series": "tensorfold:generation_tokens_total", "values": "0+20x6"},
        ], [self.check(30, 6), self.check(30, 6, readout=True)])
        self.evaluate([], [self.check(30), self.check(30, readout=True)])

    def test_vllm_rate_fallback_is_preserved_but_tensorfold_rate_is_not_activity(self):
        for engine in ("vllm", "tensorfold"):
            with self.subTest(engine=engine):
                self.evaluate([
                    {"series": f"{engine}:generation_tokens_total", "values": "0+10x6"},
                ], [self.check(30, 1 if engine == "vllm" else None),
                    self.check(30, 2, readout=True)])

    def test_waiting_without_running_metric_and_stale_series(self):
        for engine in ("vllm", "tensorfold"):
            with self.subTest(engine=engine):
                self.evaluate([
                    {"series": f"{engine}:num_requests_waiting", "values": "1 1 stale"},
                    {"series": f"{engine}:num_requests_waiting_total", "values": "99+0x2"},
                ], [self.check(0, 1), self.check(5, 1), self.check(10),
                    self.check(10, readout=True)])

    def test_real_http_parsers_and_loop_preserve_timing_errors_and_playlist(self):
        # The query tests above establish equivalent raw metric answers.
        # Drive those answers through the REAL query helpers and display PATCH,
        # not a replacement thinking_now() or set_display().
        for route in ("prom", "dsquery"):
            for readout_kind in ("value", "empty", "error"):
                with self.subTest(route=route, readout=readout_kind):
                    poller = load_poller()
                    poller.ENV.update(POLL_INTERVAL="5", THINK_MIN_SECONDS="10",
                                      PROMQL="", PROMQL_VALUE="")
                    answers = iter([False, True, True, None, True, False, True, False])
                    patches, pushes = [], []
                    poller.ensure_installation = lambda: "100"
                    poller.current_display_state = lambda _iname: False
                    poller.compose_webp = lambda text: "stub:" + text
                    poller.push_image = lambda image: (pushes.append(image) or (True, 200))

                    def fake_http(url, headers=None, payload=None, method="GET"):
                        if method == "PATCH":
                            patches.append(payload)
                            return 204, None
                        if route == "dsquery" and method == "GET":
                            return 404, None
                        if route == "prom" and method == "POST":
                            return None, None
                        query = (payload["queries"][0]["expr"] if method == "POST"
                                 else parse_qs(urlsplit(url).query)["query"][0])
                        readout = query == poller.value_promql()
                        if not readout:
                            self.assertEqual(query, poller.DEFAULT_PROMQL)
                        value = ({"value": 23.8, "empty": False, "error": None}[readout_kind]
                                 if readout else next(answers))
                        if value is None:
                            return 200, {"status": "error", "results": {"A": {"error": "bad_data"}}}
                        samples = [] if value is False else [float(value)]
                        if method == "POST":
                            return 200, {"results": {"A": {"data": {"frames": [
                                {"data": {"values": [[0], samples]}}
                            ]}}}}
                        return 200, {"status": "success", "data": {"result": [
                            {"value": [0, str(sample)]} for sample in samples
                        ]}}

                    poller.http_json = fake_http
                    poller.run(sleeper=lambda _seconds: None, max_polls=8)
                    self.assertEqual(patches, [
                        {"enabled": True, "pinned": True},
                        {"enabled": False, "pinned": False},
                    ])
                    self.assertEqual(pushes, ["stub:23.8"] if readout_kind == "value" else [])

    def test_rendered_compose_preserves_defaults_overrides_and_identity(self):
        variables = yaml.safe_load((ROLE / "vars/main.yaml").read_text())
        variables.update(
            timezone="Australia/Sydney", docker_storage_folder="/test",
            tronbyt_vllm_thinking_folder="/test/tronbyt-thinking",
            tronbyt_vllm_thinking_grafana_ip="192.0.2.1",
            tronbyt_vllm_thinking_local_ip="192.0.2.2",
            grafana_thinking_api_token="test-grafana",
            tronbyt_thinking_api_key="test-tronbyt",
        )
        rendered = Environment(undefined=StrictUndefined).from_string(
            (ROLE / "templates/docker_compose.yaml.j2").read_text()).render(**variables)
        service = yaml.safe_load(rendered)["services"]["tronbyt-thinking"]
        env = dict(item.split("=", 1) for item in service["environment"])
        self.assertEqual(env["POLL_INTERVAL"], "5")
        self.assertEqual(env["THINK_MIN_SECONDS"], "10")
        self.assertEqual(env["TRONBYT_INSTALLATION_ID"], "vllm-thinking")
        self.assertEqual(service["container_name"], "tronbyt-thinking")
        with patch.dict(os.environ, env):
            self.poller.refresh_env()
            self.assertEqual(self.poller.promql(), self.poller.DEFAULT_PROMQL)
            self.assertEqual(self.poller.value_promql(), self.poller.DEFAULT_PROMQL_VALUE)
        with patch.dict(os.environ, PROMQL=" vector(1) ", PROMQL_VALUE=" vector(42) "):
            self.poller.refresh_env()
            self.assertEqual(self.poller.promql(), "vector(1)")
            self.assertEqual(self.poller.value_promql(), "vector(42)")


if __name__ == "__main__":
    unittest.main()
