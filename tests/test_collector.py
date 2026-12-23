"""Exercise the shipped pipelines using a real collector and local endpoints."""

import argparse
import collections
import copy
import http.server
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request

import yaml

from identity_fixture import IdentityCases

ROOT = Path(__file__).resolve().parents[1]
OPTIONS = None


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def attributes(values):
    return [{"key": key, "value": {"stringValue": value}} for key, value in values.items()]


def unpack(items):
    return {item["key"]: next(iter(item["value"].values())) for item in items}


class MetricsHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/metrics/":
            body = b'''# TYPE litellm_guardrail_requests_total counter
litellm_guardrail_requests_total{guardrail_name="prompt-policy",status="error",hook_type="pre_call"} 2
'''
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.end_headers()
            self.wfile.write(body)
            return
        body = b'''# TYPE vllm:requests_total counter
vllm:requests_total{model_name="llama3"} 4
# TYPE vllm:latency_seconds histogram
vllm:latency_seconds_bucket{le="0.5",model_name="llama3"} 2
vllm:latency_seconds_bucket{le="+Inf",model_name="llama3"} 4
vllm:latency_seconds_sum{model_name="llama3"} 3
vllm:latency_seconds_count{model_name="llama3"} 4
# TYPE DCGM_FI_DEV_GPU_UTIL gauge
DCGM_FI_DEV_GPU_UTIL{namespace="workload-ns",pod="inference-pod",container="vllm"} 42
'''
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class CollectorIntegration(IdentityCases, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="collector-test-")
        cls.addClassCleanup(cls.temp.cleanup)
        cls.directory = Path(cls.temp.name)
        key_file = cls.directory / "litellm-metrics-key"
        key_file.write_text("test-metrics-key")
        cls.env = dict(os.environ, API_KEY="test-key", ELASTICSEARCH_PASSWORD="test-password",
                       K8S_CLUSTER_NAME="test-cluster", SUSE_AI_NAMESPACE="ai-test",
                       GPU_NAMESPACE="gpu-test", VLLM_METRICS_PORT="8000", OTEL_RESOURCE_ATTRIBUTES="",
                       LITELLM_NAMESPACE="ai-test", LITELLM_METRICS_KEY_FILE=str(key_file))
        for key in ("MILVUS_METRICS_ENDPOINT", "QDRANT_METRICS_ENDPOINT", "ELASTICSEARCH_ENDPOINT"):
            cls.env.pop(key, None)
        cls.original = yaml.safe_load((ROOT / "collector-config.yaml").read_text())
        result = subprocess.run([OPTIONS.collector, "validate", "--config", str(ROOT / "collector-config.yaml")],
                                env=cls.env, capture_output=True, text=True, timeout=30)
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)
        result = subprocess.run([OPTIONS.collector, "validate", "--config", str(ROOT / "collector-config.yaml"),
                                 "--config", str(ROOT / "litellm-receiver.yaml")],
                                env=cls.env, capture_output=True, text=True, timeout=30)
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)

        cls.servers = []
        for _ in range(2):
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MetricsHandler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            cls.servers.append(server)
            cls.addClassCleanup(server.server_close)
            cls.addClassCleanup(server.shutdown)
        targets = [f"127.0.0.1:{s.server_port}" for s in cls.servers]
        cls.targets = targets
        cls.env["GPU_METRICS_PORT"] = str(cls.servers[0].server_port)
        cls.env['VLLM_METRICS_PORT'] = '(' + '|'.join(str(s.server_port) for s in cls.servers) + ')'
        config = copy.deepcopy(cls.original)
        for profile in ("litellm-receiver-no-auth.yaml", "milvus.yaml", "qdrant.yaml", "opensearch.yaml"):
            overlay = yaml.safe_load((ROOT / profile).read_text())
            for section in ("receivers", "processors"):
                config[section].update(overlay.get(section, {}))
            config["service"]["pipelines"].update(overlay["service"]["pipelines"])
        cls.env["LITELLM_METRICS_PORT"] = cls.env["VLLM_METRICS_PORT"]
        cls.port, cls.es_port = free_port(), free_port()
        config["receivers"]["otlp"] = {"protocols": {"http": {"endpoint": f"127.0.0.1:{cls.port}"}}}
        config["receivers"]["otlp/elasticsearch-test"] = {"protocols": {"http": {"endpoint": f"127.0.0.1:{cls.es_port}"}}}
        config["receivers"].pop("jaeger")
        config["receivers"].pop("elasticsearch")
        for job in config["receivers"]["prometheus"]["config"]["scrape_configs"]:
            job["scrape_interval"], job["scrape_timeout"] = "1s", "1s"
            if "kubernetes_sd_configs" in job:
                job.pop("kubernetes_sd_configs")
                is_vllm = job["job_name"] == "vllm"
                labels = {"__meta_kubernetes_service_name": "my-vllm" if is_vllm else "nvidia-dcgm-exporter",
                          "__meta_kubernetes_namespace": "ai-test" if is_vllm else "gpu-test"}
                discovery = cls.directory / (job["job_name"] + ".json")
                discovery.write_text(json.dumps([
                    {"targets": [target], "labels": {**labels, '__meta_kubernetes_pod_uid': f'pod-{index}',
                                                     '__meta_kubernetes_pod_node_name': f'node-{index}'}}
                    for index, target in enumerate(targets if is_vllm else targets[:1])]))
                job["file_sd_configs"] = [{"files": [str(discovery)]}]
            else:
                for group in job["static_configs"]:
                    group["targets"] = targets[:1]
        for product in ("milvus", "qdrant"):
            # This suite covers external static overrides. The database-profile
            # suite exercises the unchanged Kubernetes discovery against an API.
            cls.env[product.upper() + "_METRICS_ENDPOINT"] = targets[0]
            for job in config["receivers"]["prometheus/" + product]["config"]["scrape_configs"]:
                job["scrape_interval"], job["scrape_timeout"] = "1s", "1s"
                if "kubernetes_sd_configs" in job:
                    job.pop("kubernetes_sd_configs")
                    job["static_configs"] = []
        for suffix, namespace in (("missing", None), ("empty", ""), ("valid", "tenant-scrape")):
            labels = {"suse_ai_product": "vllm", "gen_ai_system": "vllm"}
            if namespace is not None:
                labels["service_namespace"] = namespace
            config["receivers"]["prometheus"]["config"]["scrape_configs"].append({
                "job_name": "scrape-namespace-" + suffix, "scrape_interval": "1s", "scrape_timeout": "1s",
                "static_configs": [{"targets": targets[:1], "labels": labels}],
            })
        job = config["receivers"]["prometheus/litellm"]["config"]["scrape_configs"][0]
        job.pop("kubernetes_sd_configs")
        job["scrape_interval"], job["scrape_timeout"] = "1s", "1s"
        discovery = cls.directory / "litellm.json"
        discovery.write_text(json.dumps([
            {"targets": [target], "labels": {
                "__meta_kubernetes_service_name": "litellm-router",
                "__meta_kubernetes_pod_uid": f"litellm-pod-{index}",
                "__meta_kubernetes_pod_name": f"litellm-{index}",
                "__meta_kubernetes_pod_node_name": f"node-{index}",
            }} for index, target in enumerate(targets)
        ]))
        job["file_sd_configs"] = [{"files": [str(discovery)]}]
        # Kubernetes discovery/enrichment and the Elasticsearch API need a deployment.
        # Keep the real relabel rules and processor chains; only replace their inputs.
        config["processors"]["k8s_attributes"] = {"passthrough": True}
        config["extensions"]["health_check"]["endpoint"] = f"127.0.0.1:{free_port()}"
        cls.health = "http://" + config["extensions"]["health_check"]["endpoint"]
        config["service"]["telemetry"] = {"metrics": {"level": "none"}}
        config['connectors']['service_graph/suse_ai']['metrics_flush_interval'] = '1s'
        config['connectors']['span_metrics']['metrics_flush_interval'] = '1s'
        config["exporters"] = {}
        cls.outputs = {}
        # Keep producer-level captures for diagnosis alongside the shared metrics exporter.
        for name, pipeline in config["service"]["pipelines"].items():
            pipeline["receivers"] = [r for r in pipeline["receivers"] if r != "jaeger"]
            if name == "metrics/elasticsearch":
                pipeline["receivers"] = ["otlp/elasticsearch-test"]
            destination = "file/" + name.replace("/", "_")
            path = cls.directory / (name.replace("/", "_") + ".jsonl")
            cls.outputs[name] = path
            config["exporters"][destination] = {"path": str(path), "format": "json", "flush_interval": "100ms"}
            pipeline["exporters"] = [
                destination if exporter == "otlp" else exporter
                for exporter in pipeline["exporters"]
            ]
            if "forward/metrics" in pipeline["exporters"]:
                pipeline["exporters"].append(destination)
        config_path = cls.directory / "config.yaml"
        config_path.write_text(yaml.safe_dump(config, sort_keys=False))
        cls.log_path = cls.directory / "collector.log"
        cls.log = cls.log_path.open("w")
        cls.addClassCleanup(cls.log.close)
        cls.process = subprocess.Popen([OPTIONS.collector, "--config", str(config_path)],
                                       env=cls.env, stdout=cls.log, stderr=cls.log)
        cls.addClassCleanup(cls.stop_collector)
        cls.wait_for(lambda: cls.healthy(), "collector health endpoint")

    def test_binary_version_matches_manifest(self):
        distribution = yaml.safe_load((ROOT / "builder-config.yaml").read_text())["dist"]
        self.assertTrue(distribution["version"])
        result = subprocess.run([OPTIONS.collector, "--version"], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), f"{distribution['name']} version {distribution['version']}")

    def test_litellm_scrapes_keep_real_replicas_and_guardrail_labels(self):
        def guardrails():
            result = {}
            for resource in self.resources("metrics/export", "resourceMetrics"):
                attrs = unpack(resource["resource"]["attributes"])
                for scope in resource.get("scopeMetrics", []):
                    for metric in scope.get("metrics", []):
                        if metric["name"].startswith("litellm_guardrail_requests"):
                            result[attrs["service.instance.id"]] = (attrs, metric)
            return result if len(result) == 2 else None

        captured = self.wait_for(guardrails, "LiteLLM guardrail metrics from both pods")
        self.assertEqual(set(captured), {"litellm-pod-0", "litellm-pod-1"})
        for instance, (attrs, metric) in captured.items():
            self.assertEqual(attrs["service.name"], "litellm")
            self.assertEqual(attrs["service.namespace"], "ai-test")
            self.assertEqual(attrs["k8s.pod.uid"], instance)
            self.assertEqual(attrs["k8s.cluster.name"], "test-cluster")
            self.assertEqual(attrs["suse.ai.product"], "litellm")
            self.assertEqual(metric["sum"]["aggregationTemporality"], 2)
            point = metric["sum"]["dataPoints"][0]
            labels = unpack(point["attributes"])
            self.assertEqual(labels["guardrail_name"], "prompt-policy")
            self.assertEqual(labels["status"], "error")
            self.assertEqual(labels["hook_type"], "pre_call")

    @classmethod
    def healthy(cls):
        try:
            with urllib.request.urlopen(cls.health, timeout=0.3) as response:
                return response.status == 200
        except OSError:
            return False

    @classmethod
    def stop_collector(cls):
        cls.process.terminate()
        try:
            cls.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            cls.process.kill()
            cls.process.wait()
            raise AssertionError("collector did not shut down within 10 seconds")

    @classmethod
    def wait_for(cls, predicate, description):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if cls.process.poll() is not None:
                raise AssertionError(cls.log_path.read_text())
            result = predicate()
            if result:
                return result
            time.sleep(0.1)
        raise AssertionError(f"Timed out waiting for {description}\n{cls.log_path.read_text()[-4000:]}")

    def send(self, signal, payload, port=None):
        request = urllib.request.Request(f"http://127.0.0.1:{port or self.port}/v1/{signal}",
                                         json.dumps(payload).encode(), {"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 200)

    def resources(self, pipeline, key):
        path = self.outputs[pipeline]
        result = []
        if path.exists():
            for line in path.read_text().splitlines():
                try:
                    result.extend(json.loads(line).get(key, []))
                except json.JSONDecodeError:
                    pass  # A file-exporter write may still be in progress.
        return result

    def signal_resources(self, signal, key):
        if signal == "metrics":
            return self.resources("metrics/export", key)
        return [row for pipeline in self.outputs if pipeline.split("/")[0] == signal
                for row in self.resources(pipeline, key)]

    def test_traces_keep_identity_and_aggregate_models(self):
        now = time.time_ns()
        spans = []
        for i, model in enumerate(["llama3", "llama3.1", "llama3", "claude"]):
            spans.append({"traceId": "1" * 32, "spanId": f"{i+1:016x}", "name": "chat", "kind": 3,
                          "startTimeUnixNano": str(now), "endTimeUnixNano": str(now + 1000000),
                          "attributes": attributes({"gen_ai.provider.name": "ollama" if i < 3 else "anthropic",
                                                    "gen_ai.request.model": model, "peer.service": "original-peer"})})
        original = {"service.name": "app", "service.namespace": "tenant-a", "host.name": "workload-host",
                    "gen_ai.system": "gateway", "gen_ai.provider.name": "resource-provider", "gen_ai.models": "existing"}
        resource = {"resource": {"attributes": attributes(original)}, "scopeSpans": [{"spans": spans}]}
        enriched = copy.deepcopy(resource)
        enriched["resource"]["attributes"] += attributes({"k8s.pod.uid": "pod-uid", "k8s.pod.name": "pod",
                                                         "k8s.node.name": "node", "k8s.namespace.name": "tenant-a"})
        for span in enriched["scopeSpans"][0]["spans"]:
            span["traceId"] = "2" * 32
        self.send("traces", {"resourceSpans": [resource, enriched]})
        self.wait_for(lambda: any(span["traceId"] == "2" * 32
                      for row in self.signal_resources("traces", "resourceSpans")
                      for scope in row["scopeSpans"] for span in scope["spans"]), "exported traces")
        rows = self.signal_resources("traces", "resourceSpans")
        seen = collections.Counter()
        for row in rows:
            relevant = [span for scope in row["scopeSpans"] for span in scope["spans"]
                        if span["traceId"] in ("1" * 32, "2" * 32)]
            if not relevant:
                continue
            values = unpack(row["resource"]["attributes"])
            self.assertEqual(values["gen_ai.models"], "existing,llama3,llama3.1,claude")
            for key, value in original.items():
                if key != "gen_ai.models":
                    self.assertEqual(values[key], value)
            if 'k8s.pod.uid' in values:
                self.assertEqual(values['k8s.cluster.name'], 'test-cluster')
                self.assertEqual(values['service.instance.id'], 'pod-uid')
            else:
                self.assertNotIn('k8s.cluster.name', values)
                self.assertNotIn('k8s.namespace.name', values)
            for span in relevant:
                seen[span["traceId"], span["spanId"]] += 1
                self.assertEqual(unpack(span["attributes"])["peer.service"], "original-peer")
        self.assertEqual(len(seen), 8)
        self.assertEqual(set(seen.values()), {1})

    def test_metrics_are_normalized_once(self):
        data = {"resourceMetrics": [{"resource": {"attributes": attributes({"service.name": "metric-app", "service.namespace": "tenant-b"})},
                 "scopeMetrics": [{"metrics": [{"name": "gen_ai.client.token.usage", "gauge": {"dataPoints": [
                     {"attributes": attributes({"GenAiSystem": "ollama", "GenAiRequestModel": "legacy", "gen_ai.request.model": "current"}),
                      "timeUnixNano": str(time.time_ns()), "asInt": "4"}]}}]}]}]}
        self.send("metrics", data)
        self.wait_for(lambda: any(m['name'] == 'gen_ai.client.token.usage'
                      for r in self.signal_resources('metrics', 'resourceMetrics')
                      for scope in r['scopeMetrics'] for m in scope['metrics']),
                      'OTLP token metrics')
        rows = self.signal_resources("metrics", "resourceMetrics")
        points = []
        for row in rows:
            for scope in row["scopeMetrics"]:
                for metric in scope["metrics"]:
                    if metric["name"] == "gen_ai.client.token.usage":
                        values = unpack(row["resource"]["attributes"])
                        self.assertEqual(values["service.name"], "metric-app")
                        self.assertEqual(values["service.namespace"], "tenant-b")
                        self.assertEqual(values["gen_ai.provider.name"], "ollama")
                        self.assertEqual(values["gen_ai.models"], "current")
                        points.extend(metric["gauge"]["dataPoints"])
        self.assertEqual(len(points), 1)
        self.assertEqual(unpack(points[0]["attributes"])["gen_ai.request.model"], "current")

    def test_span_legacy_attributes_preserve_current_values(self):
        now = time.time_ns()
        self.send("traces", {"resourceSpans": [{"resource": {"attributes": attributes({"service.name": "legacy-app", "gen_ai.system": "litellm"})},
            "scopeSpans": [{"spans": [{"traceId": "3" * 32, "spanId": "0000000000000001", "name": "chat", "kind": 3,
                "startTimeUnixNano": str(now), "endTimeUnixNano": str(now + 1000000),
                "attributes": attributes({"GenAiSystem": "ollama", "gen_ai.provider.name": "openai",
                    "GenAiRequestModel": "legacy-model", "gen_ai.request.model": "current-model",
                    "GenAiOperationName": "legacy-operation", "gen_ai.operation.name": "chat"})}]}]}]})
        def legacy_resource():
            return next((row for row in self.resources("traces", "resourceSpans")
                         if unpack(row["resource"]["attributes"])["service.name"] == "legacy-app"), None)
        row = self.wait_for(legacy_resource, "legacy trace normalization")
        values = unpack(row["resource"]["attributes"])
        self.assertEqual(values["gen_ai.system"], "litellm")
        self.assertEqual(values["gen_ai.provider.name"], "openai")
        self.assertEqual(values["gen_ai.models"], "current-model")
        span = unpack(row["scopeSpans"][0]["spans"][0]["attributes"])
        self.assertEqual(span["gen_ai.operation.name"], "chat")

    def test_scraped_namespaces_are_normalized_without_kubernetes_metadata(self):
        expected = {"scrape-namespace-missing": "default", "scrape-namespace-empty": "default",
                    "scrape-namespace-valid": "tenant-scrape"}
        def resources():
            return [r for r in self.resources("metrics/prometheus", "resourceMetrics")
                    if unpack(r["resource"]["attributes"]).get("service.name") in expected]
        self.wait_for(lambda: {unpack(r["resource"]["attributes"])["service.name"] for r in resources()} == set(expected),
                      "scraped namespace cases")
        for row in resources():
            values = unpack(row["resource"]["attributes"])
            self.assertEqual(values["service.namespace"], expected[values["service.name"]])
            self.assertEqual(values["suse.ai.product"], "vllm")
            self.assertFalse(any(k.startswith("k8s.") for k in values))
            for scope in row["scopeMetrics"]:
                for metric in scope["metrics"]:
                    for payload in ("gauge", "sum", "histogram"):
                        for point in metric.get(payload, {}).get("dataPoints", []):
                            labels = unpack(point.get("attributes", []))
                            if "service_namespace" in labels:
                                self.assertEqual(labels["service_namespace"], values["service.namespace"])

    def test_scraper_resources_keep_target_identity(self):
        def scrape_resources():
            expected = {"my-vllm", "milvus", "qdrant", "nvidia-dcgm-exporter"}
            rows = [row for pipeline in ("metrics/prometheus", "metrics/milvus", "metrics/qdrant")
                    for row in self.resources(pipeline, "resourceMetrics")
                    if unpack(row["resource"]["attributes"]).get("service.name") in expected]
            names = {unpack(row["resource"]["attributes"]).get("service.name") for row in rows}
            return rows if names == expected else None
        rows = self.wait_for(scrape_resources, "all scraper jobs")
        vllm_instances = set()
        histogram_seen = False
        for row in rows:
            values = unpack(row["resource"]["attributes"])
            name = values["service.name"]
            self.assertEqual(values["service.namespace"], "gpu-test" if name == "nvidia-dcgm-exporter" else "ai-test")
            if name == "my-vllm":
                self.assertEqual(values['suse.ai.product'], 'vllm')
                self.assertEqual(values['k8s.cluster.name'], 'test-cluster')
                self.assertEqual(values['service.instance.id'], values['k8s.pod.uid'])
                self.assertEqual(values["gen_ai.system"], "vllm")
                self.assertEqual(values["gen_ai.provider.name"], "vllm")
                vllm_instances.add(values["service.instance.id"])
            elif name in ("milvus", "qdrant"):
                self.assertEqual(values['suse.ai.product'], name)
                self.assertNotIn('k8s.cluster.name', values,
                                 'Static remote scrape targets do not prove Kubernetes identity')
                self.assertEqual(values["db.system"], name)
                self.assertEqual(values["db.system.name"], name)
            else:
                self.assertEqual(values["hw.type"], "gpu")
                self.assertEqual(values['k8s.cluster.name'], 'test-cluster')
                self.assertEqual(values['k8s.node.name'], 'node-0')
                self.assertNotIn("gen_ai.system", values)
            for scope in row["scopeMetrics"]:
                for metric in scope["metrics"]:
                    for kind in ("gauge", "sum", "histogram"):
                        for point in metric.get(kind, {}).get("dataPoints", []):
                            labels = unpack(point.get("attributes", []))
                            self.assertEqual(labels["service_name"], name)
                            if name == "my-vllm" and "model_name" in labels:
                                self.assertEqual(labels["gen_ai.request.model"], "llama3")
                            if name == 'nvidia-dcgm-exporter' and metric['name'] == 'DCGM_FI_DEV_GPU_UTIL':
                                self.assertEqual(labels['pod_namespace'], 'workload-ns')
                                self.assertEqual(labels['pod_name'], 'inference-pod')
                                self.assertEqual(labels['container_name'], 'vllm')
                    if name == "my-vllm" and metric["name"].startswith("vllm:") and "histogram" in metric:
                        histogram_seen = True
                        self.assertEqual(int(metric["histogram"]["dataPoints"][0]["count"]), 4)
        self.assertEqual(vllm_instances, {'pod-0', 'pod-1'})
        self.assertTrue(histogram_seen, "native latency histograms must survive normalization")

    def test_logs_preserve_source(self):
        original = {"service.name": "log-app", "service.namespace": "tenant-c", "host.name": "log-host"}
        self.send("logs", {"resourceLogs": [{"resource": {"attributes": attributes(original)}, "scopeLogs": [
            {"logRecords": [{"timeUnixNano": str(time.time_ns()), "body": {"stringValue": "hello"}}]}]}]})
        rows = self.wait_for(lambda: self.resources("logs", "resourceLogs"), "logs")
        self.assertEqual(len(rows), 1)
        values = unpack(rows[0]["resource"]["attributes"])
        for key, value in original.items():
            self.assertEqual(values[key], value)
        self.assertNotIn('k8s.cluster.name', values)

    def test_elasticsearch_resource_identity(self):
        self.send("metrics", {"resourceMetrics": [{"resource": {"attributes": attributes({"elasticsearch.node.name": "node-a"})},
            "scopeMetrics": [{"metrics": [{"name": "elasticsearch.node.fs.disk.total", "gauge": {"dataPoints": [
                {"timeUnixNano": str(time.time_ns()), "asInt": "1024"}]}}]}]}]}, port=self.es_port)
        rows = self.wait_for(lambda: self.resources("metrics/elasticsearch", "resourceMetrics"), "Elasticsearch resource")
        values = unpack(rows[0]["resource"]["attributes"])
        self.assertEqual(values["service.name"], "opensearch")
        self.assertEqual(values["service.namespace"], "ai-test")
        self.assertEqual(values["db.system"], "opensearch")
        self.assertEqual(values["db.system.name"], "opensearch")
        self.assertEqual(values['suse.ai.product'], 'opensearch')
        self.assertEqual(values["elasticsearch.node.name"], "node-a")
        self.assertEqual(values["k8s.cluster.name"], "test-cluster")
        self.assertEqual(values["k8s.namespace.name"], "ai-test")
        self.assertNotIn("k8s.pod.uid", values)
        self.assertNotIn("service.instance.id", values)

    def test_relationship_observations_and_span_metric_units(self):
        now = time.time_ns()
        client = {'traceId': 'd' * 32, 'spanId': 'd' * 16, 'name': 'chat remote', 'kind': 3,
                  'startTimeUnixNano': str(now - 100000000), 'endTimeUnixNano': str(now),
                  'attributes': attributes({'gen_ai.system': 'openai', 'gen_ai.request.model': 'remote-model',
                                            'server.address': 'inference.example', 'server.port': '443'})}
        server = {'traceId': 'd' * 32, 'spanId': 'e' * 16, 'parentSpanId': 'd' * 16,
                  'name': 'POST /chat', 'kind': 2,
                  'startTimeUnixNano': str(now - 90000000), 'endTimeUnixNano': str(now)}
        self.send('traces', {'resourceSpans': [
            {'resource': {'attributes': attributes({'service.name': 'relation-client', 'service.namespace': 'front',
                'service.instance.id': 'client-1'})}, 'scopeSpans': [{'spans': [client]}]},
            {'resource': {'attributes': attributes({'service.name': 'relation-server', 'service.namespace': 'back',
                'service.instance.id': 'server-1'})}, 'scopeSpans': [{'spans': [server]}]},
        ]})
        def observations():
            result = []
            for row in self.resources('metrics/suse_ai_observations', 'resourceMetrics'):
                for scope in row['scopeMetrics']:
                    for metric in scope['metrics']:
                        result.append((unpack(row.get('resource', {}).get('attributes', [])), metric))
            return result
        self.wait_for(lambda: any(m['name'] == 'suse.ai.service.calls' and
                      any(unpack(dp['attributes']).get('client') == 'relation-client'
                          for dp in m['gauge']['dataPoints']) for _, m in observations()),
                      'relation-client service-call observations')
        self.assertNotIn('suse.ai.model.observations', {m['name'] for _, m in observations()})
        traces = [r for r in self.resources('traces', 'resourceSpans')
                  if unpack(r['resource']['attributes']).get('service.name') == 'relation-client']
        self.assertTrue(traces)
        self.assertNotIn('k8s.cluster.name', unpack(traces[0]['resource']['attributes']))
        exported = [s for r in traces for scope in r['scopeSpans'] for s in scope['spans']]
        self.assertEqual(len(exported), 1)
        self.assertEqual(unpack(exported[0]['attributes'])['gen_ai.request.model'], 'remote-model')
        calls = [unpack(dp['attributes']) for _, m in observations() if m['name'] == 'suse.ai.service.calls'
                 for dp in m['gauge']['dataPoints']]
        self.assertTrue(any(c.get('client') == 'relation-client' and c.get('server') == 'relation-server'
                        and c['client_service.namespace'] == 'front' and c['server_service.namespace'] == 'back'
                        for c in calls), calls)

        def recorded_duration():
            # A cumulative histogram can emit a zero baseline before its first observation.
            for row in self.resources('metrics', 'resourceMetrics'):
                if unpack(row.get('resource', {}).get('attributes', [])).get('service.name') != 'relation-client':
                    continue
                for scope in row['scopeMetrics']:
                    for metric in scope['metrics']:
                        if metric['name'] != 'otel_span.duration':
                            continue
                        for point in metric['histogram']['dataPoints']:
                            if int(point.get('count', 0)) > 0:
                                return metric['unit'], point
            return None

        unit, point = self.wait_for(recorded_duration, 'non-empty relation-client duration histogram')
        self.assertEqual(unit, 's')
        self.assertEqual(int(point['count']), 1)
        self.assertAlmostEqual(point['sum'], 0.1)
        labels = unpack(point['attributes'])
        self.assertEqual(labels['service.namespace'], 'front')
        self.assertEqual(labels['service.instance.id'], 'client-1')
        time.sleep(3)  # Observe multiple idle service-graph flushes.
        call_points = [dp for _, m in observations() if m['name'] == 'suse.ai.service.calls'
                       for dp in m['gauge']['dataPoints']
                       if unpack(dp['attributes']).get('client') == 'relation-client']
        self.assertEqual(sum(int(dp['asInt']) for dp in call_points), 1,
                         'Cached service-graph counters must not refresh an idle relationship')

    def test_explicit_client_observations_are_scoped_and_do_not_refresh_when_idle(self):
        resource = {'service.name': 'resolved-client', 'service.namespace': '',
                    'k8s.namespace.name': 'caller-ns', 'k8s.cluster.name': 'cluster-one'}
        peer = {'server.address': 'ollama.target-ns.svc.cluster.local',
                'suse.ai.peer.service.name': 'resolved-target',
                'suse.ai.peer.service.namespace': 'target-ns',
                'suse.ai.peer.cluster': 'cluster-one'}
        def send(values, kind=3, overrides=None):
            now = time.time_ns()
            self.send('traces', {'resourceSpans': [{
                'resource': {'attributes': attributes({**resource, **(overrides or {})})},
                'scopeSpans': [{'spans': [{'traceId': 'f' * 32, 'spanId': 'f' * 16,
                    'name': 'resolved call', 'kind': kind,
                    'startTimeUnixNano': str(now - 1000000), 'endTimeUnixNano': str(now),
                    'attributes': attributes(values)}]}]}]})
        def points():
            return [dp for row in self.resources('metrics/suse_ai_observations', 'resourceMetrics')
                    for scope in row['scopeMetrics'] for metric in scope['metrics']
                    if metric['name'] == 'suse.ai.service.calls'
                    for dp in metric['gauge']['dataPoints']
                    if unpack(dp['attributes']).get('client') == 'resolved-client']
        send(peer)
        self.wait_for(points, 'resolved client observation')
        self.assertEqual(sum(int(p['asInt']) for p in points()), 1)
        labels = unpack(points()[0]['attributes'])
        self.assertEqual((labels['client_service.namespace'], labels['server_service.namespace']),
                         ('caller-ns', 'target-ns'))
        self.assertEqual(labels['server'], 'resolved-target')
        self.assertEqual(labels['connection_type'], '')
        # Ordinary HTTP children, server spans and unresolved/wrong-cluster peers
        # cannot count the provider call again or refresh its topology edge.
        for key in peer:
            send({k: v for k, v in peer.items() if k != key})
            send({**peer, key: ''})
        send(peer, kind=2)
        send({**peer, 'suse.ai.peer.cluster': 'cluster-two'})
        send(peer, overrides={'suse.ai.managed': 'false'})
        for _ in range(3):
            send({'server.address': peer['server.address']})
            time.sleep(1)
        self.assertEqual(sum(int(p['asInt']) for p in points()), 1,
                         'Unrelated batches must not emit zero-count idle observations')


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--collector", required=True, type=lambda path: str(Path(path).resolve()))
    OPTIONS, remaining = parser.parse_known_args()
    unittest.main(argv=[__file__, *remaining], verbosity=2)
