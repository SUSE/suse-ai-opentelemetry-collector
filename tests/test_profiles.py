"""Validate profile composition with the Collector; exercise empty Kubernetes discovery."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import itertools
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from urllib.parse import parse_qs, urlsplit
import urllib.request

import yaml

ROOT = Path(__file__).resolve().parents[1]
OPTIONS = None
PROFILES = ('milvus.yaml', 'qdrant.yaml', 'opensearch.yaml', 'kubeflow.yaml',
            'examples/ollama-runtime.yaml', 'examples/workload-probes.yaml')
LITELLM_MODES = (None, 'litellm-receiver.yaml', 'litellm-receiver-no-auth.yaml')


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def unexpected_log(line):
    if 'Failed to scrape' in line or 'connection refused' in line or '"level":"error"' in line:
        return True
    if '"level":"warn"' not in line:
        return False
    record = json.loads(line)
    message = record.get('msg', '')
    # Keep the startup deprecation visible without treating it as a discovery failure.
    batch_notice = (record.get('otelcol.component.id') == 'batch'
                    and record.get('otelcol.component.kind') == 'processor'
                    and message.startswith('The batch processor is deprecated.'))
    return 'alias is deprecated' not in message and not batch_notice


class EmptyKubernetes(BaseHTTPRequestHandler):
    """Kubernetes list/watch API with no products, pods, Services or Endpoints."""
    requests = []
    closing = threading.Event()
    kinds = {'pods': 'Pod', 'services': 'Service', 'endpoints': 'Endpoints',
             'nodes': 'Node', 'namespaces': 'Namespace', 'replicasets': 'ReplicaSet',
             'deployments': 'Deployment', 'statefulsets': 'StatefulSet',
             'daemonsets': 'DaemonSet', 'jobs': 'Job', 'cronjobs': 'CronJob'}

    def do_GET(self):
        parsed = urlsplit(self.path)
        self.requests.append(parsed.path)
        kind = self.kinds.get(parsed.path.rsplit('/', 1)[-1])
        if kind is None:
            self.send_error(404)
            return
        api = 'apps/v1' if '/apis/apps/' in parsed.path else 'batch/v1' if '/apis/batch/' in parsed.path else 'v1'
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        try:
            if parse_qs(parsed.query).get('watch') == ['true']:
                self.wfile.write(json.dumps({'type': 'BOOKMARK', 'object': {
                    'apiVersion': api, 'kind': kind, 'metadata': {
                        'resourceVersion': '1', 'annotations': {'k8s.io/initial-events-end': 'true'}}}}).encode() + b'\n')
                self.wfile.flush()
                self.closing.wait(60)
            else:
                self.wfile.write(json.dumps({'apiVersion': api, 'kind': kind + 'List',
                                            'metadata': {'resourceVersion': '1'}, 'items': []}).encode())
        except (BrokenPipeError, ConnectionResetError):
            # Watch clients disconnect when the collector stops.
            pass

    def log_message(self, *_args):
        pass


class ProfileIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if OPTIONS.evidence_dir:
            cls.directory = Path(OPTIONS.evidence_dir)
            cls.directory.mkdir(parents=True, exist_ok=True)
        else:
            cls.temp = tempfile.TemporaryDirectory(prefix='collector-profiles-')
            cls.addClassCleanup(cls.temp.cleanup)
            cls.directory = Path(cls.temp.name)
        cls.env = dict(os.environ, API_KEY='test-key', ELASTICSEARCH_PASSWORD='test-password',
                       K8S_CLUSTER_NAME='test-cluster', SUSE_AI_NAMESPACE='ai-test',
                       GPU_NAMESPACE='gpu-test', OTEL_RESOURCE_ATTRIBUTES='', OTLP_INSECURE='true',
                       KUBEFLOW_METRICS_TOKEN_FILE=str(ROOT / 'tests/fixtures/litellm-metrics-key'),
                       LITELLM_METRICS_KEY_FILE=str(ROOT / 'tests/fixtures/litellm-metrics-key'))
        for name in ('OTLP_ENDPOINT', 'OTLP_HTTP_ENDPOINT', 'OTLP_HTTP_CA_FILE'):
            cls.env.pop(name, None)
        cls.base = yaml.safe_load((ROOT / 'collector-config.yaml').read_text())

    def command(self, action, profiles):
        args = [OPTIONS.collector, action, '--config=' + str(ROOT / 'collector-config.yaml')]
        return args + ['--config=' + str(ROOT / p) for p in profiles]

    def assert_export_routes(self, pipelines, exporter):
        self.assertEqual(pipelines['metrics/export']['receivers'], ['forward/metrics'])
        for name, pipeline in pipelines.items():
            if name == 'traces':
                base_exporters = self.base['service']['pipelines']['traces']['exporters']
                self.assertIn('otlp', base_exporters)
                expected = [exporter if e == 'otlp' else e for e in base_exporters]
            elif name.startswith('metrics') and name != 'metrics/export':
                expected = ['forward/metrics']
            else:
                expected = [exporter]
            self.assertEqual(pipeline['exporters'], expected, name)

    def test_all_supported_combinations(self):
        combinations = []
        for mode, flags in itertools.product(LITELLM_MODES, itertools.product((False, True), repeat=len(PROFILES))):
            profiles = [p for p, enabled in zip(PROFILES, flags) if enabled]
            if mode:
                profiles.append(mode)
            # Base must be first. Optional profiles commute: check both orders.
            orders = [profiles]
            if len(profiles) > 1:
                orders.append(list(reversed(profiles)))
            combinations.append((mode, profiles, orders))

        def check(ordered):
            validation = subprocess.run(self.command('validate', ordered), env=self.env,
                                        capture_output=True, text=True, timeout=30)
            merged = None
            if validation.returncode == 0:
                merged = subprocess.run(self.command('print-config', ordered) + ['--format=yaml'],
                                        env=self.env, capture_output=True, text=True, timeout=30)
            return validation, merged

        count = 0
        ordered_count = 0
        with ThreadPoolExecutor(max_workers=OPTIONS.validation_workers) as pool, \
                (self.directory / 'profile-validation.log').open('w', buffering=1) as output:
            checks = {tuple(ordered): pool.submit(check, ordered)
                      for _, _, orders in combinations for ordered in orders}
            for mode, profiles, orders in combinations:
                expected_pipelines = set(self.base['service']['pipelines'])
                expected_extensions = set(self.base['service']['extensions'])
                expected_receivers = set(self.base['receivers'])
                for profile in profiles:
                    extra = yaml.safe_load((ROOT / profile).read_text())
                    expected_pipelines.update(extra['service']['pipelines'])
                    expected_extensions.update(extra.get('extensions', {}))
                    expected_receivers.update(extra['receivers'])
                for ordered in orders:
                    with self.subTest(profiles=ordered):
                        result, merged_result = checks.pop(tuple(ordered)).result()
                        output.write('validate ' + ','.join(ordered or ['base-only']) + f': exit={result.returncode}\n')
                        output.write(result.stdout + result.stderr)
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                        result = merged_result
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                        merged = yaml.safe_load(result.stdout)
                        self.assert_export_routes(merged['service']['pipelines'], 'otlp')
                        self.assertEqual(set(merged['service']['pipelines']), expected_pipelines)
                        self.assertEqual(set(merged['service']['extensions']), expected_extensions)
                        self.assertEqual(set(merged['receivers']), expected_receivers)
                        self.assertEqual([j['job_name'] for j in merged['receivers']['prometheus']['config']['scrape_configs']],
                                         ['vllm', 'gpu-metrics'])
                        for name, pipeline in self.base['service']['pipelines'].items():
                            self.assertEqual(merged['service']['pipelines'][name], pipeline)
                        for profile in profiles:
                            extra = yaml.safe_load((ROOT / profile).read_text())
                            for name, pipeline in extra['service']['pipelines'].items():
                                self.assertEqual(merged['service']['pipelines'][name], pipeline)
                        for product in ('milvus', 'qdrant', 'opensearch'):
                            hook = merged['processors']['transform/' + product + '_peer']['trace_statements']
                            self.assertEqual(len(hook), int(product + '.yaml' in profiles),
                                             'Only the loaded profile may populate its peer hook')
                        for product in ('milvus', 'qdrant'):
                            if product + '.yaml' in profiles:
                                pipeline = merged['service']['pipelines']['metrics/' + product]
                                self.assertEqual(pipeline['receivers'], ['prometheus/' + product])
                        if mode:
                            job = merged['receivers']['prometheus/litellm']['config']['scrape_configs'][0]
                            auth = job.get('authorization')
                            if mode == 'litellm-receiver.yaml':
                                self.assertEqual(auth['credentials_file'], self.env['LITELLM_METRICS_KEY_FILE'])
                                self.assertEqual(auth['type'], 'Bearer')
                            else:
                                self.assertIsNone(auth)
                        ordered_count += 1
                count += 1
            output.write(f'PASS: {count} supported profile combinations; {ordered_count} ordered validations '
                         f'and {ordered_count} merged-configuration assertions.\n')
        self.assertEqual(count, 192)
        self.assertEqual(ordered_count, 375)
        print(f'PASS: {count} profile combinations; pipelines, receivers and extensions preserved.', flush=True)

    def test_ai_factory_topology_preserves_otlp(self):
        env = dict(self.env, AIF_TOPOLOGY_ENDPOINT='http://127.0.0.1:18081',
                   AIF_TOPOLOGY_API_KEY='topology-test-only', AIF_FACTORY_ID='north',
                   AIF_TOPOLOGY_STREAM_ID='inventory-1', OTLP_HTTP_ENDPOINT='https://otlp.example.com')

        def resolved(profiles):
            result = subprocess.run(self.command('print-config', profiles) + ['--format=yaml'],
                                    env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn(env['AIF_TOPOLOGY_API_KEY'], result.stdout)
            return yaml.safe_load(result.stdout)

        for profiles in ([], ['otlp-http.yaml']):
            with self.subTest(profiles=profiles):
                base = resolved(profiles)
                self.assertNotIn('topology/axes', base['exporters'])
                merged = resolved([*profiles, 'examples/ai-factory-topology.yaml'])
                exporter = merged['exporters'].pop('topology/axes')
                self.assertEqual(exporter['ai_factory'], {
                    'factory_id': 'north', 'stream_id': 'inventory-1', 'wait_for_both': True})
                axes = merged['service']['pipelines'].pop('metrics/axes')
                self.assertEqual(axes['receivers'], ['otlp'])
                self.assertEqual(axes['exporters'], ['topology/axes'])
                self.assertEqual(merged, base)

    def test_otlp_http_changes_only_export(self):
        def resolved(profiles, env, transport):
            # print-config validates the merged configuration. Use the fixture key to check the header.
            result = subprocess.run(self.command('print-config', profiles) + ['--mode=unredacted'],
                                    env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            config = yaml.safe_load(result.stdout)
            pipelines = config['service']['pipelines']
            self.assert_export_routes(pipelines, transport)
            for pipeline in pipelines.values():
                del pipeline['exporters']
            exporter = config['exporters'][transport]
            if transport == 'otlp_http':
                del config['exporters']['otlp_http']
            return config, exporter

        litellm_profiles = LITELLM_MODES[1:]
        bundles = [()] + [(profile,) for profile in (*PROFILES, *litellm_profiles)]
        bundles.extend((*PROFILES, mode) for mode in litellm_profiles)
        for profiles in bundles:
            grpc_env = dict(self.env, OTLP_ENDPOINT='grpc.example.com:443')
            expected, _ = resolved(profiles, grpc_env, 'otlp')
            for endpoint, ca_file in (('https://otlp.example.com', ''),
                                      ('https://otlp.example.com:443', '/etc/otel/tenant-ca.pem')):
                with self.subTest(profiles=profiles, endpoint=endpoint):
                    env = dict(grpc_env, OTLP_HTTP_ENDPOINT=endpoint)
                    if ca_file:
                        env['OTLP_HTTP_CA_FILE'] = ca_file
                    actual, exporter = resolved((*profiles, 'otlp-http.yaml'), env, 'otlp_http')
                    # Also checks that HTTP alone adds no product pipelines, receivers or peer hooks.
                    self.assertEqual(actual, expected)
                    self.assertEqual(exporter['endpoint'], endpoint)
                    self.assertEqual(exporter['encoding'], 'proto')
                    self.assertEqual(exporter['headers'], [
                        {'name': 'Authorization', 'value': 'SUSEObservability ' + self.env['API_KEY']}])
                    tls = exporter.get('tls', {})
                    self.assertEqual(tls.get('ca_file', ''), ca_file)
                    self.assertFalse(tls.get('insecure'))
                    self.assertFalse(tls.get('insecure_skip_verify'))
                    for signal in ('traces', 'metrics', 'logs'):
                        self.assertFalse(exporter[signal + '_endpoint'])

    def test_http_profile_requires_its_own_endpoint(self):
        env = dict(self.env, OTLP_ENDPOINT='grpc.example.com:4317')
        result = subprocess.run(self.command('validate', ['otlp-http.yaml']), env=env,
                                capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('at least one endpoint must be specified', result.stderr)

    def test_missing_metrics_key_fails_closed(self):
        env = dict(self.env, LITELLM_METRICS_KEY_FILE=str(self.directory / 'not-mounted'))
        result = subprocess.run(self.command('validate', ['litellm-receiver.yaml']), env=env,
                                capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('authorization credentials file', result.stderr)
        self.assertIn('no such file', result.stderr)
        (self.directory / 'missing-key.log').write_text(result.stdout + result.stderr)
        result = subprocess.run(self.command('validate', ['litellm-receiver-no-auth.yaml']), env=env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_batch_notice_does_not_hide_discovery_failures(self):
        def log(level='warn', component='batch', message='The batch processor is deprecated.'):
            return json.dumps({'level': level, 'otelcol.component.id': component,
                               'otelcol.component.kind': 'processor', 'msg': message},
                              separators=(',', ':'))

        self.assertFalse(unexpected_log(log()))
        self.assertTrue(unexpected_log(log(level='error')))
        self.assertTrue(unexpected_log(log(component='other')))
        self.assertTrue(unexpected_log(log(message='Failed to scrape target')))
        self.assertTrue(unexpected_log(log(message='connection refused')))
        self.assertTrue(unexpected_log(log(message='unexpected batch warning')))

    def test_base_without_products_has_no_scrape_or_connection_errors(self):
        EmptyKubernetes.requests = []
        EmptyKubernetes.closing.clear()
        server = ThreadingHTTPServer(('127.0.0.1', 0), EmptyKubernetes)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(EmptyKubernetes.closing.set)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        kubeconfig = self.directory / 'empty-kubeconfig.yaml'
        kubeconfig.write_text(yaml.safe_dump({
            'apiVersion': 'v1', 'kind': 'Config', 'current-context': 'fixture',
            'contexts': [{'name': 'fixture', 'context': {'cluster': 'fixture', 'user': 'fixture'}}],
            'clusters': [{'name': 'fixture', 'cluster': {'server': f'http://127.0.0.1:{server.server_port}'}}],
            'users': [{'name': 'fixture', 'user': {}}],
        }))
        config = copy.deepcopy(self.base)
        self.assertNotIn('elasticsearch', config['receivers'])
        self.assertNotIn('metrics/elasticsearch', config['service']['pipelines'])
        for job in config['receivers']['prometheus']['config']['scrape_configs']:
            self.assertNotIn('static_configs', job)
            job['kubernetes_sd_configs'][0]['kubeconfig_file'] = str(kubeconfig)
        config['processors']['k8s_attributes']['auth_type'] = 'kubeConfig'
        # Local ports/export replace only deployment-specific I/O; keep discovery,
        # relabel rules, processors, pipelines and the actual 10-second intervals.
        for receiver in ('otlp', 'jaeger'):
            for protocol in config['receivers'][receiver]['protocols'].values():
                protocol['endpoint'] = f'127.0.0.1:{free_port()}'
        health = f'127.0.0.1:{free_port()}'
        config['extensions']['health_check']['endpoint'] = health
        config['exporters'] = {'file/empty': {'path': str(self.directory / 'empty-metrics.jsonl')}}
        for pipeline in config['service']['pipelines'].values():
            pipeline['exporters'] = ['file/empty' if e == 'otlp' else e for e in pipeline['exporters']]
        config['service']['telemetry'] = {'logs': {'level': 'debug', 'encoding': 'json'}, 'metrics': {'level': 'none'}}
        path = self.directory / 'empty-config.yaml'
        path.write_text(yaml.safe_dump(config, sort_keys=False))
        env = dict(self.env, KUBECONFIG=str(kubeconfig))
        env.pop('ELASTICSEARCH_PASSWORD', None)
        log_path = self.directory / 'empty-products-collector.log'
        with log_path.open('w') as log:
            process = subprocess.Popen([OPTIONS.collector, '--config=' + str(path)], env=env, stdout=log, stderr=log)
            try:
                deadline = time.monotonic() + 25
                while time.monotonic() < deadline:
                    self.assertIsNone(process.poll(), log_path.read_text())
                    try:
                        with urllib.request.urlopen('http://' + health, timeout=1) as response:
                            if response.status == 200:
                                break
                    except OSError:
                        time.sleep(0.1)
                else:
                    self.fail('Collector did not become healthy: ' + log_path.read_text())
                # More than two full scrape intervals with valid empty discovery.
                time.sleep(22)
                self.assertIsNone(process.poll(), log_path.read_text())
            finally:
                if process.poll() is None:
                    process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
        content = log_path.read_text()
        self.assertEqual(process.returncode, 0, content)
        errors = [line for line in content.splitlines() if unexpected_log(line)]
        self.assertEqual(errors, [], '\n'.join(errors))
        for namespace in ('ai-test', 'gpu-test'):
            for resource in ('pods', 'services', 'endpoints'):
                self.assertIn(f'/api/v1/namespaces/{namespace}/{resource}', EmptyKubernetes.requests)
        (self.directory / 'empty-kubernetes-requests.json').write_text(json.dumps(EmptyKubernetes.requests, indent=2) + '\n')
        print('PASS: empty Kubernetes API for 22s with no scrape or connection errors. '
              'Known alias and batch processor deprecations excluded.', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--collector', required=True)
    parser.add_argument('--evidence-dir')
    parser.add_argument('--validation-workers', type=int, choices=range(1, 9), default=1,
                        help='Concurrent configuration checks (default: 1; use 4 for QEMU)')
    OPTIONS, remaining = parser.parse_known_args()
    unittest.main(argv=[__file__] + remaining, verbosity=2)
