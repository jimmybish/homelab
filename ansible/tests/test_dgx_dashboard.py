"""Render the dashboard and evaluate its real queries with Prometheus promtool.

Run with PROMTOOL=/path/to/promtool python3 -m unittest discover \
    -s ansible/tests -p test_dgx_dashboard.py
"""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from jinja2 import Environment, StrictUndefined
import yaml


TEMPLATE = (Path(__file__).resolve().parents[1]
            / "roles/grafana/templates/dashboards/dgx-spark-vllm.json.j2")


class DgxDashboardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        template = Environment(
            undefined=StrictUndefined,
            variable_start_string="[[", variable_end_string="]]",
        ).from_string(TEMPLATE.read_text())
        dashboard = json.loads(template.render(
            grafana_prometheus_uid="test-prometheus", internal_domain="example.internal"))
        cls.queries = {}
        for panel_id, panel in dashboard["spec"]["elements"].items():
            for query in panel["spec"]["data"]["spec"]["queries"]:
                spec = query["spec"]
                cls.queries[panel_id, spec["refId"]] = (
                    spec["query"]["spec"]["expr"]
                    .replace("$__rate_interval", "5m")
                    .replace("$__range_s", "300")
                    .replace("$__range", "5m"))
        cls.promtool = os.environ.get("PROMTOOL", "promtool")

    def check(self, panel, value=None, ref="A", labels="{}"):
        return {
            "expr": self.queries[f"panel-{panel}", ref],
            "eval_time": "5m",
            "exp_samples": [] if value is None else [{"labels": labels, "value": value}],
        }

    def evaluate(self, series, checks):
        with tempfile.TemporaryDirectory(prefix="dgx-dashboard-") as directory:
            path = Path(directory) / "tests.yaml"
            path.write_text(yaml.safe_dump({
                "evaluation_interval": "1m",
                "tests": [{
                    "interval": "1m", "input_series": series,
                    "promql_expr_test": checks,
                }],
            }))
            result = subprocess.run(
                [self.promtool, "test", "rules", str(path)],
                text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout)

    @staticmethod
    def series(engine):
        labels = '{model_name="qwen"}' if engine == "vllm" else ""
        result = []

        def metric(name, values, extra_labels=None):
            result.append({
                "series": f"{engine}:{name}{labels if extra_labels is None else extra_labels}",
                "values": values,
            })

        for name, increment in (
            ("prompt_tokens_total", 1200), ("generation_tokens_total", 600),
            ("spec_decode_num_accepted_tokens_total", 300),
            ("spec_decode_num_draft_tokens_total", 600),
        ):
            metric(name, f"0+{increment}x5")
        metric("num_requests_running", "2+0x5")
        metric("num_requests_waiting", "3+0x5")
        metric("kv_cache_usage_perc", "0.4+0x5")
        scale = 1 if engine == "vllm" else 2
        tpot = ("inter_token_latency_seconds" if engine == "vllm"
                else "request_time_per_output_token_seconds")
        for name, edges in (
            ("time_to_first_token_seconds", [scale, 2 * scale]),
            ("e2e_request_latency_seconds", [scale, 2 * scale]),
            (tpot, [scale / 100, scale / 50]),
        ):
            for edge, increment in zip([*edges, "+Inf"], [60, 120, 120]):
                bucket_labels = (labels[:-1] + f',le="{edge}"}}' if labels
                                 else f'{{le="{edge}"}}')
                metric(f"{name}_bucket", f"0+{increment}x5", bucket_labels)
        if engine == "vllm":
            metric("num_requests_swapped", "1+0x5")
            metric("prefix_cache_hits_total", "0+300x5")
            metric("prefix_cache_queries_total", "0+600x5")
        else:
            # Aliases must not be added to the spec_decode counters a second time.
            metric("mtp_accepted_total", "0+30000x5")
            metric("mtp_drafted_total", "0+60000x5")
        for status, increment in [(200, 60), (400, 12)]:
            name = ("http_requests_total" if engine == "vllm"
                    else "tensorfold:requests_total")
            labels = (f'job="vllm",handler="/v1/chat/completions",status="{status}"'
                      if engine == "vllm"
                      else f'job="tensorfold",key="test",status="{status}"')
            result.append({"series": f"{name}{{{labels}}}",
                           "values": f"0+{increment}x5"})
        return result

    def common_checks(self):
        return [
            self.check(1, 9000), self.check(2, 3000), self.check(3, 6000),
            self.check(101, 0.105), self.check(102, 0.063), self.check(103, 0.021),
            self.check(4, 30), self.check(5, 10), self.check(44, 10),
            self.check(8, 10), self.check(8, 20, "B"), self.check(8, 30, "C"),
            self.check(20, 20), self.check(20, 10, "B"),
            self.check(6, 50), self.check(7, 2), self.check(7, 3, "B"),
            self.check(9, 1.2), self.check(9, 1, "B"), self.check(9, 0.2, "C"),
        ]

    def test_vllm_only_preserves_existing_metrics(self):
        series = self.series("vllm") + [{
            "series": 'http_requests_total{job="vllm",handler="/health",status="200"}',
            "values": "0+6000x5",
        }, {
            "series": 'http_requests_total{job="other",handler="/v1/models",status="200"}',
            "values": "0+6000x5",
        }]
        self.evaluate(series, self.common_checks() + [
            self.check(11, 40), self.check(12, 50), self.check(7, 1, "C"),
            self.check(14, 1), self.check(14, 1.9, "B"), self.check(14, 1.98, "C"),
            self.check(15, 0.01), self.check(17, 1),
            self.check(21, 10, labels='{model_name="qwen"}'),
            self.check(22, 1.9, labels='{model_name="qwen"}'),
            self.check(23, 3, labels='{model_name="qwen"}'),
        ])

    def test_tensorfold_only_uses_matching_metrics_without_fake_zeros(self):
        self.evaluate(self.series("tensorfold"), self.common_checks() + [
            self.check(14, 2), self.check(14, 3.8, "B"), self.check(14, 3.96, "C"),
            self.check(15, 0.02), self.check(17, 2),
            self.check(21, 10, labels='{model_name="TensorFold"}'),
            self.check(22, 3.8, labels='{model_name="TensorFold"}'),
            self.check(23, 3, labels='{model_name="TensorFold"}'),
            self.check(7, ref="C"),
            *[self.check(panel) for panel in [11, 12, 13, 16, 18, 19, 41]],
        ])

    def test_overlap_keeps_histograms_separate_and_counts_both_token_streams(self):
        self.evaluate(self.series("vllm") + self.series("tensorfold"), [
            self.check(1, 18000), self.check(5, 20), self.check(101, 0.21),
            self.check(6, 50), self.check(7, 4), self.check(7, 6, "B"),
            self.check(9, 2.4), self.check(9, 2, "B"), self.check(9, 0.4, "C"),
            self.check(14, 1), self.check(14, 1.9, "B"), self.check(14, 1.98, "C"),
            self.check(15, 0.01), self.check(17, 1),
        ])

    def test_legacy_vllm_tpot_and_cache_names_still_work(self):
        series = self.series("vllm")
        for sample in series:
            sample["series"] = (
                sample["series"]
                .replace("inter_token_latency_seconds", "time_per_output_token_seconds")
                .replace("kv_cache_usage_perc", "gpu_cache_usage_perc")
                .replace("prefix_cache_hits_total", "prefix_cache_hits")
                .replace("prefix_cache_queries_total", "prefix_cache_queries"))
        self.evaluate(series, [
            self.check(15, 0.01), self.check(11, 40), self.check(12, 50),
        ])

    def test_missing_engine_metrics_remain_unavailable(self):
        self.evaluate([], [
            self.check(panel) for panel in
            [1, 4, 5, 6, 7, 9, 11, 12, 13, 14, 15, 16, 17, 18, 19, 21, 22, 23]
        ])

    def test_all_rendered_queries_parse_as_recording_rules(self):
        with tempfile.TemporaryDirectory(prefix="dgx-dashboard-") as directory:
            path = Path(directory) / "rules.yaml"
            path.write_text(yaml.safe_dump({"groups": [{
                "name": "dashboard",
                "rules": [
                    {"record": f"dashboard:query_{index}", "expr": expression}
                    for index, expression in enumerate(self.queries.values())
                ],
            }]}))
            result = subprocess.run(
                [self.promtool, "check", "rules", str(path)],
                text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout)


if __name__ == "__main__":
    unittest.main()
