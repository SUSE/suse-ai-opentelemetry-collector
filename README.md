# SUSE AI OpenTelemetry Collector

A custom [OpenTelemetry Collector](https://opentelemetry.io/docs/collector/) distribution built with [OCB](https://opentelemetry.io/docs/collector/custom-collector/) for monitoring SUSE AI infrastructure.

It is based on the **Kubernetes distribution** of the OpenTelemetry Collector, extended with the **Elasticsearch receiver** and an optional **Topology exporter**. The default configuration collects traces, metrics, and logs from GenAI components (Ollama, vLLM, Milvus, Open WebUI, etc.), normalizes their resource attributes, and forwards standard OTLP telemetry to [SUSE Observability](https://www.suse.com/products/observability/) or another OTel backend.

## Components

The distribution starts from the [opentelemetry-collector-contrib Kubernetes distribution](https://github.com/open-telemetry/opentelemetry-collector-releases/tree/main/distributions/otelcol-k8s) and adds:

- **Elasticsearch receiver** -- scrapes cluster and node-level metrics from Elasticsearch and OpenSearch instances.
- **Topology exporter** (custom, in [`topologyexporter/`](topologyexporter/)) -- supports an opt-in [AI Factory and Offline Evaluation metrics profile](#ai-factory-and-offline-evaluation-topology) and a separate legacy traces integration. The default configuration uses standard resource telemetry for topology.

### Kubernetes distribution highlights

Because this collector inherits the K8s distribution, it ships with Kubernetes-native receivers and processors out of the box:

| Category | Notable components |
|---|---|
| **Receivers** | OTLP, Prometheus, Kubernetes Cluster/Events/Objects, Kubelet Stats, File Log, Journald, Host Metrics, Jaeger, Zipkin |
| **Processors** | K8s Attributes, Resource Detection, Batch, Memory Limiter, Filter, Transform, Tail Sampling, and more |
| **Exporters** | OTLP/HTTP, Debug, File, Load Balancing, OTel Arrow |
| **Extensions** | Health Check, K8s Observer, K8s Leader Elector, OAuth2, OIDC Auth, PProf, ZPages |
| **Connectors** | Service Graph, Span Metrics, Routing, Count, Failover, Round Robin |

See [`builder-config.yaml`](builder-config.yaml) for the full component manifest and [`collector-config.yaml`](collector-config.yaml) for a reference pipeline configuration.

Optional [workload observation overlays](examples/README.md) provide per-pod
HTTP availability checks and Ollama process residency metrics with real pod UID
identity. OpenSearch aggregate metrics remain separate from per-pod probes.
The image bundles these profiles as `/otelcol/workload-probes.yaml` and
`/otelcol/ollama-runtime.yaml`, alongside `/otelcol/litellm-receiver.yaml`.
Enable them with additional `--config` arguments; no external config download is
needed. Each profile and all three together are validated during image builds.

### Explicit client dependencies

`count/suse_ai_clients` accepts only CLIENT spans with an observed nonempty
`server.address` and explicitly resolved `suse.ai.peer.service.name`,
`suse.ai.peer.service.namespace` and `suse.ai.peer.cluster`. The peer cluster must
equal the caller's actual `k8s.cluster.name`; unresolved, ambiguous and cross-cluster
targets must not be assigned these attributes. Instrumentation must verify target
identities against the actual deployment, not infer them from a provider name.

Namespace normalization runs before the connector. Its per-batch delta observations
are converted to `suse.ai.service.calls` and use the same AI service relation mapping
as paired servicegraph observations. No server spans, target components or synthetic
Kubernetes metadata are created. Zero counts are filtered, so unrelated trace batches
cannot refresh an idle dependency. Both sources can observe one call; these gauges
serve topology freshness, not request-volume charts. Record peer attributes on one
provider CLIENT span only, not its native HTTP child.

Count is already included in this distribution at 0.160.0 (upstream alpha). The same
configuration is tested with Contrib 0.156.0. Services retain the companion's canonical
namespace/name identifiers, including its existing cross-cluster identity limitation.

### Database client observations

`transform/suse_ai_database` normalizes `db.system` to `db.system.name` on database
spans before the connectors run. On CLIENT spans only, it also maps legacy
`net.peer.name` / `net.peer.ip` / `net.peer.port` to `server.address` / `server.port`.
Nonempty canonical attributes win; no destination identity is promoted to the
calling resource, and no missing port or Kubernetes metadata is invented.

The AI StackPack can display unresolved Milvus, Qdrant, OpenSearch and Elasticsearch
endpoints as client-observed dependencies. A database system without an address
does not identify a destination. These observations are scoped to the caller and
endpoint and do not claim server metrics or health. To connect a known native
database service, configure an exact endpoint-to-service association with the
peer attributes described above. SDKs need only standard database attributes;
the Collector can provide the verified association. See the
[StackPack example](https://github.com/StackVista/suse-stackpacks/tree/feat-suse-ai-stackpack-v2/examples/suse-ai#databases-observed-from-client-spans)
for the configuration and identity/expiry policy.

## Building

Requires Go 1.26.10 or newer. The container and CI use Go 1.26.10. Both Go modules enforce this minimum, including when the distribution is regenerated. Build the checked-in distribution:

```bash
cd suse-ai-opentelemetry-collector
go build -mod=readonly -o otelcol-custom .
./otelcol-custom --version
```

The distribution version is `0.167.0`, using the upstream 0.167.0 Kubernetes
distribution and Elasticsearch receiver. It is set in `builder-config.yaml`
and embedded in the generated executable.

To regenerate it from the manifest, install `go.opentelemetry.io/collector/cmd/builder@v0.167.0` and run `builder --config builder-config.yaml` from the repository root.

### Updating components

The script [`scripts/update-collector.sh`](scripts/update-collector.sh) downloads the official K8s and contrib manifests from the selected release tag, merges in the Elasticsearch receiver and local Topology exporter, then regenerates, builds, and validates the distribution. It requires Go, curl, jq, and Mike Farah's yq v4.

```bash
bash scripts/update-collector.sh v0.167.0
```

Omit the tag to select the latest stable release. If the new release needs a newer Go version than the Containerfile provides, the update fails with a message to update the build image before publishing.
The updater also resets the distribution version to the selected upstream tag.

### Container image

```bash
docker build -f Containerfile -t suse-ai-otelcol .
```

The image is published to `ghcr.io/suse/suse-ai-opentelemetry-collector` when collector source, configuration, or build inputs change on `main`, and on published releases. Both amd64 and arm64 images are built. Each image build validates its bundled collector configuration.

## Running

The default configuration is for a Kubernetes gateway. Supply the deployment variables below and mount `collector-config.yaml` when overriding the image's bundled configuration.

```bash
# From the repository root, after building locally:
./suse-ai-opentelemetry-collector/otelcol-custom validate --config collector-config.yaml
./suse-ai-opentelemetry-collector/otelcol-custom --config collector-config.yaml
```

| Variable | Default / purpose |
| --- | --- |
| `API_KEY` | Required SUSE Observability API key; sent in the OTLP authorization header |
| `K8S_CLUSTER_NAME` | `local`; set this to the actual cluster name |
| `SUSE_AI_NAMESPACE` | `suse-private-ai`; application discovery and explicitly configured product namespace |
| `OTLP_ENDPOINT` | gRPC host and port. Defaults to `suse-observability-otel-collector.suse-observability.svc.cluster.local:4317`. |
| `OTLP_HTTP_ENDPOINT` | Required when loading `otlp-http.yaml`. Set the HTTPS base URL of the OTLP gateway. |
| `OTLP_HTTP_CA_FILE` | Optional path to a PEM certificate-authority bundle mounted in the Collector container. When unset, the exporter uses system trust. |
| `OTLP_INSECURE` | gRPC only. Defaults to `true` for the in-cluster plaintext endpoint. Set to `false` for gRPC with TLS. |
| `VLLM_METRICS_PORT` | `8000`; discovered vLLM service port |
| `GPU_NAMESPACE` / `GPU_METRICS_PORT` | `gpu-operator` / `9400`; DCGM exporter discovery |

The Kubernetes service account needs read access (`get`, `list`, `watch`) to pods and their workload owners for enrichment, and services/endpoints for Prometheus discovery. Include namespaces, nodes, ReplicaSets, Deployments, StatefulSets, DaemonSets, Jobs, and CronJobs for the configured metadata extraction. Existing `service.namespace` takes precedence; otherwise the pod's namespace is used, followed by `default` for resources without a namespace. Kubernetes cluster identity is added only when pod or node metadata is present. A trace without Kubernetes metadata is still exported.

Milvus, Qdrant and OpenSearch inputs are disabled in the base; enable their bundled profiles only when deployed (see below). vLLM and DCGM use Kubernetes endpoint discovery and have no scrape targets when their matching Services are absent. Discovery still requires a reachable Kubernetes API and the RBAC permissions above. To use another OTLP backend, configure its endpoint, TLS, and authorization headers in the exporter. Configure the receiving SUSE Observability OTel collector to supply resource topology to `sts_topo_opentelemetry_collector`; the SUSE AI collector sends OTLP and does not publish directly to Kafka. Verify the integration with `sts topology-sync list` and `sts topology-sync describe` against that backend.

The collector exposes OTLP on **4317** (gRPC) and **4318** (HTTP), Jaeger on **14250** (gRPC) and **14268** (Thrift HTTP), and a health endpoint on **13133**.

### Export over OTLP/HTTP

gRPC is the default. To switch an existing base + Milvus deployment to HTTP,
append the bundled profile to `command.extraArgs` and set `OTLP_HTTP_ENDPOINT`
in `extraEnvs`. Keep your existing `API_KEY` Secret reference and other list entries.
The HTTPS gateway address depends on the installation, so the profile requires
an explicit URL and the Collector reports a configuration error if it is missing.

```diff
 command:
   extraArgs:
     - --config=/otelcol/collector-config.yaml
     - --config=/otelcol/milvus.yaml
+    - --config=/otelcol/otlp-http.yaml
 extraEnvs:
   - name: API_KEY
     valueFrom:
       secretKeyRef:
         name: suse-observability-credentials
         key: api-key
+  - name: OTLP_HTTP_ENDPOINT
+    value: https://otlp.example.com
```

`https://otlp.example.com:443` also works. The exporter verifies the server
certificate, sends protobuf with the existing `SUSEObservability` authorization
header, and appends `/v1/traces`, `/v1/metrics`, or `/v1/logs` to the base URL
for every enabled profile. If your gateway uses a private CA, mount its PEM
bundle in the Collector and set `OTLP_HTTP_CA_FILE` to the mounted path. Use
the DNS name on the gateway certificate.

Set `exporters: [forward/metrics]` on a custom metrics pipeline to follow
the bundled export route. It uses gRPC by default and switches to HTTP when
you load `otlp-http.yaml`. Custom pipelines that name the `otlp` exporter
continue to use the gRPC destination in `OTLP_ENDPOINT`.
If you tested an earlier revision of this profile, move the HTTPS URL from
`OTLP_ENDPOINT` to `OTLP_HTTP_ENDPOINT`.

## Telemetry behavior

Each original trace, metric, and log follows a single OTLP export path. The `span_metrics` connector separately generates `otel_span.*` request metrics. The default configuration preserves trace IDs, span IDs, service identity, host identity, and existing canonical GenAI values. It has no sampling or Kubernetes-presence filter.

Native v2 mappings retain model usage from original GenAI spans and SDK metrics.
Application details link to usage by service identity without adding a direct
application-to-model communication edge or a Count connector. The Service Graph connector produces
`suse.ai.service.calls` for real paired CLIENT/SERVER spans. Cumulative-to-delta
conversion and zero-increment filtering prevent its cache from refreshing idle
relationships. These gauges describe observations, not billing or request-rate
measurements. Keep both sides of each trace on the same Collector instance;
multiple gateways require trace-aware routing.

Span duration histograms use seconds and include service namespace and instance
identity. Disable the `span_metrics` connector in both pipelines if another
gateway already generates the same measurements.

Span and metric context is promoted to missing resource attributes. Distinct model names are appended to the comma-separated `gen_ai.models` value within each resource batch, preserving existing entries. This is batch aggregation, not persistent model inventory. Legacy PascalCase attributes and `gen_ai.system` are accepted; span-level provider values take precedence over a resource-level legacy-system fallback when the resource provider is missing.

A nonempty `gen_ai.agent.name` takes precedence over legacy naming. When the
canonical name is absent or empty, a nonempty `traceloop.entity.name` is copied
only for `traceloop.span.kind=agent`. Unusable names do not create named agents.
Missing and empty `service.namespace` values are normalized before connectors
and export: use a nonempty actual `k8s.namespace.name`, otherwise `default`.
Nonempty service namespaces are preserved, and existing `service_namespace`
metric labels follow the normalized resource. For example, an empty service
namespace in pod namespace `team-a` becomes `team-a`; an explicit `team-b` wins.
No Kubernetes metadata is fabricated for external workloads. Stock OpenTelemetry
0.1.4 still requires cluster metadata in its base mappings; this Collector
normalization does not fix that separate companion limitation.

Scraped vLLM resources carry `gen_ai.system` and `gen_ai.provider.name`; Milvus, Qdrant, and OpenSearch carry `db.system` and `db.system.name`. Known product scrapes set `suse.ai.product` for the v2 presentations. vLLM discovery scrapes individual pod endpoints and uses their pod UID as the instance identity; configure the SDK with that same UID and service identity. Static targets retain their supplied target identity without invented Kubernetes metadata. DCGM discovery supplies node identity and normalizes workload pod labels for GPU charts. GPU exporter resources use `hw.type=gpu`. Native metric names, including `vllm:`, and histogram buckets are preserved. vLLM's `model_name` is also available as `gen_ai.request.model`.

## Validation

```bash
cd topologyexporter
go test -mod=readonly -race ./...
go vet ./...
cd ..
python3 -m pip install -r tests/requirements.txt
python3 tests/test_collector.py --collector ./suse-ai-opentelemetry-collector/otelcol-custom
```

The integration tests run the actual collector against localhost endpoints and check traces, logs, metric normalization, model aggregation, resource identity, and scraper histograms. They replace Kubernetes discovery/enrichment and the Elasticsearch API input for isolation; deployment RBAC, credentials, and downstream synchronization still require a connected cluster. CI also runs the exporter tests under the generated collector's dependency versions.

The optional topology exporter supports a positive `timeout` (default `10s`), cancels outstanding requests during shutdown, and masks its API key in configuration output and transport errors. The legacy trace stream is fixed to `suse-ai/collector`. Its `cluster_name` option supplies a metadata label.

## AI Factory and Offline Evaluation topology

The [optional overlay](examples/ai-factory-topology.yaml) adds a read-only
`metrics/axes` pipeline to the existing OTLP receiver. Route both producers
through that receiver. Standard OTLP export continues to carry the original
metrics to the component and relation mappings. The extra pipeline posts
component snapshots with the same identifiers, names and types, plus domain
and layer fields. It sends no relations and makes no backend queries.

Supply the receiver's write token as `AIF_TOPOLOGY_API_KEY` through your secret
manager. Set the base URL, the exact `factory_id` point label and a dedicated
stream ID. Load the example from the source tree or mount it separately.

```bash
export AIF_TOPOLOGY_ENDPOINT=https://observability.example.org
export AIF_FACTORY_ID=north
export AIF_TOPOLOGY_STREAM_ID=north1
./suse-ai-opentelemetry-collector/otelcol-custom validate \
  --config collector-config.yaml --config examples/ai-factory-topology.yaml
```

Use the same two configuration arguments to run the Collector. The receiver
must accept `sts-api-key` on `POST /receiver/stsAgent/intake`. The metrics
profile never sends the token in the URL or follows redirects. Provision a
matching external topology source and sync separately. The integration type
is `aifaxes`, the instance URL is the stream ID and the topic is
`sts_topo_aifaxes_<stream_id>`. The component template consumes `data.name`,
`typeName`, `layerName`, `layerIdentifier`, `domainName` and optional
`domainIdentifier`. Keep the type and display name aligned with the OTel
mappings because the external source can override them during merging.

| Gauge or sum | Components | Domain and layer |
| --- | --- | --- |
| `aif_blueprint_info` | AI Factory Blueprint | AI Factory / Blueprints |
| `aif_workload_info` | AI Workload | AI Factory / Workloads |
| `aif_component_release_status` | AI Workload component | Target cluster / Releases |
| `aif_evaluation_cases` | MLflow Experiment, Evaluation Suite, Evaluation Comparison | AI Evaluation / Experiments, Test Suites, Evaluations |
| `aif_evaluation_exact_match_ratio` | Evaluated Agent Version | AI Evaluation / Agent Versions |

Use one writer per stream across all Collector replicas. The exporter rejects
duplicate writers to the same endpoint and stream in one process. Use distinct
streams and sources for independent inventories. Stream IDs use lowercase
letters, digits and hyphens and must start with a letter or digit. The
`factory_id` filter selects points within a trusted pipeline. Isolate untrusted
senders at the receiver.

Each flush combines recent observations across batches, deduplicated by URN.
The example sets `wait_for_both: true` so the first snapshot requires a live
component from each inventory. Leave it disabled for a single producer.
Each component expires after `retention` since the last accepted observation.
Choose a retention period longer than the slowest producer's refresh interval.
A release uses `target_cluster_id` for identity and requires one unambiguous
`cluster_name` for its native domain. Missing, unknown or conflicting cluster
names suppress that release while those observations remain live.

The exporter refreshes the snapshot every `flush_interval` and once on shutdown.
After the last component expires it sends an empty snapshot and stops until
new data arrives. A failed request is retried with the current inventory on
the next tick. State is in memory. Configure source expiry longer than the
flush interval to clean up contributions when a writer stops.

## Architecture

See [`ARCH.md`](ARCH.md) for a detailed description of the three-layer observability approach (instrumentation, collection, and virtual topology).

## Optional LiteLLM receiver

The image includes `/otelcol/litellm-receiver.yaml` for protected metrics and
`/otelcol/litellm-receiver-no-auth.yaml` for public metrics. Choose exactly one. Enable it with both
`--config=/otelcol/collector-config.yaml --config=/otelcol/litellm-receiver.yaml`.
Set the actual `K8S_CLUSTER_NAME` and `LITELLM_NAMESPACE` (default `suse-private-ai`);
`LITELLM_SERVICE_NAME`, `LITELLM_K8S_SERVICE_NAME`, and `LITELLM_METRICS_PORT` default
to `litellm`, `litellm-router`, and `4000`. Grant the service account read access
to services/endpoints/pods in that namespace. This adds a separate metrics pipeline.

Enable LiteLLM's `prometheus` callback and configure access to `/metrics/`. Either
allow unauthenticated private metrics via `require_auth_for_metrics_endpoint: false`
or use the authenticated profile with a mounted key as described below. Use a single scrape owner. Pod UIDs provide
real replica identity; native metric labels and cumulative counters are retained.
When also using LiteLLM's `otel` callback, configure matching service namespace/name
and instance identity in the SDK.


The authenticated scrape job uses:

```yaml
authorization:
  type: Bearer
  credentials_file: ${env:LITELLM_METRICS_KEY_FILE:-/etc/litellm-metrics/key}
```

Set `litellm_settings.require_auth_for_metrics_endpoint: true` and
`litellm_settings.callbacks: [prometheus]` in LiteLLM. Put a key accepted by that
proxy in the `key` entry of a Kubernetes Secret named `litellm-metrics`, in the
Collector namespace. The profile reads the file, not the key value from an env
var. A missing file fails Collector validation/startup. An unreadable file or a
wrong key causes a failed scrape (`up=0`); there is no anonymous fallback. Prometheus reads
the file on each request, so mount the Secret directory without `subPath` to
allow Kubernetes Secret updates to reach it.

For `litellm_settings.require_auth_for_metrics_endpoint: false`, select
`/otelcol/litellm-receiver-no-auth.yaml`. It sends no Authorization header and
requires neither the Secret nor `LITELLM_METRICS_KEY_FILE`. Do not load both
LiteLLM variants. An empty path or an optional Secret is not the public mode.

Complete Helm values, including the exact `extraVolumes`, `extraVolumeMounts`
and `extraEnvs`, are in [authenticated LiteLLM](examples/helm-litellm-auth.yaml)
and [public LiteLLM](examples/helm-litellm-no-auth.yaml). They target the upstream
`opentelemetry-collector` chart (rendered with version 0.178.0). These examples
set `configMap.create: false` and pass the bundled base first through
`command.extraArgs`; the chart must not load `/conf/relay.yaml` as well. The
Secret's `0440` mode and pod group `10001` allow the image's non-root user to read
it. Set the real cluster/namespace and the existing backend API-key Secret.

## Kubeflow and KServe metrics

Add `--config=/otelcol/kubeflow.yaml` after the base configuration to scrape
Pipelines, Workflow Controller, KServe Controller and model pods. It retains
the demo selectors and per-pod resource identity. Controller scrapes use the
projected ServiceAccount token and require `GET /metrics` RBAC. The default
HTTPS settings accept the demo's self-signed certificates; configure a CA and
`KUBEFLOW_METRICS_INSECURE_SKIP_VERIFY=false` for verified TLS. See
[the Kubeflow profile guide](knowledge/kubeflow.md) for all settings, ports,
RBAC and migration from a ConfigMap overlay.

## Optional product inputs

The image bundles these independent profiles beside the base config. Add one
`--config=/otelcol/<file>` entry to Helm `command.extraArgs` for each product you
run; omit it to disable that input. No image/config edits or GitHub downloads are
needed. For example, base + Milvus + Qdrant:

```yaml
command:
  name: otelcol/otelcol-custom
  extraArgs:
    - --config=/otelcol/collector-config.yaml
    - --config=/otelcol/milvus.yaml
    - --config=/otelcol/qdrant.yaml
```

| Bundled profile | Environment variables and defaults |
| --- | --- |
| `/otelcol/milvus.yaml` | `MILVUS_K8S_SERVICE_NAME=milvus`; `MILVUS_SERVICE_NAME=milvus`; `MILVUS_METRICS_PORT=9091`; `MILVUS_NAMESPACE=<SUSE_AI_NAMESPACE>` |
| `/otelcol/qdrant.yaml` | `QDRANT_K8S_SERVICE_NAME=qdrant`; `QDRANT_SERVICE_NAME=qdrant`; `QDRANT_METRICS_PORT=6333`; `QDRANT_NAMESPACE=<SUSE_AI_NAMESPACE>` |
| `/otelcol/opensearch.yaml` | `ELASTICSEARCH_K8S_SERVICE_NAME=opensearch-cluster-master-headless`; `ELASTICSEARCH_NAMESPACE=<SUSE_AI_NAMESPACE>`; `ELASTICSEARCH_PORT=9200`; `ELASTICSEARCH_ENDPOINT=http://<Service>.<namespace>.svc.<K8S_CLUSTER_DOMAIN>:<port>`; `ELASTICSEARCH_USERNAME=admin`; `ELASTICSEARCH_PASSWORD` required for secured clusters; `ELASTICSEARCH_SERVICE_NAME=opensearch`; `ELASTICSEARCH_SYSTEM=opensearch` |
| `/otelcol/kubeflow.yaml` | `KUBEFLOW_NAMESPACE=kubeflow`; `KSERVE_NAMESPACE=kubeflow-user-example-com`; projected ServiceAccount token for protected controller scrapes |

In 0.164.1, Milvus and Qdrant discover ready pod-backed Kubernetes Endpoints for
the configured Service, namespace and metrics target port. Each resource carries
`service.instance.id=k8s.pod.uid`, pod name, node, namespace and cluster.
Logical service names, namespace, DB system and product labels are retained.
`SUSE_AI_NAMESPACE` defaults to `suse-private-ai`; set `K8S_CLUSTER_NAME` to the
Collector's actual cluster. Discovery needs get/list/watch permissions on
Services, Endpoints and Pods; the Helm examples include these rules.

**Static fallback:** a nonempty `MILVUS_METRICS_ENDPOINT` or
`QDRANT_METRICS_ENDPOINT` selects only the corresponding static job, disabling
that product's discovered targets. This keeps external `host:port` overrides
working. Unset or empty means discovery; it does not mean retrying a failed
Service scrape. Remove existing local endpoint overrides when upgrading to get
per-pod instances. Static jobs keep their endpoint instance ID, without pod or
node identity. The base configuration still requires Kubernetes API access.

**Cluster scope:** OpenSearch aggregate metrics and static fallbacks receive
`k8s.cluster.name` only when their endpoint exactly matches the configured
Service FQDN and port in the Collector's cluster, or you explicitly set
`MILVUS_TARGET_IN_CLUSTER=true`, `QDRANT_TARGET_IN_CLUSTER=true` or
`ELASTICSEARCH_TARGET_IN_CLUSTER=true` after verifying a local alias/IP.
These flags default to false. External endpoints receive no local cluster.
Local aggregate resources also get `k8s.namespace.name`, never a pod UID.
Existing cluster attributes are preserved. `K8S_CLUSTER_DOMAIN` defaults to
`cluster.local`; the cluster name must be nonempty for aggregate enrichment.

Milvus/Qdrant targets are `host:port` (no URL scheme). The OpenSearch endpoint is
a URL; use HTTPS for secured clusters. Existing `ELASTICSEARCH_*` names remain
supported for both OpenSearch and Elasticsearch. Supply passwords with
`extraEnvs[].valueFrom.secretKeyRef`, for example:

```yaml
extraEnvs:
  # Append to the common extraEnvs in the complete examples above.
  - name: ELASTICSEARCH_ENDPOINT
    value: https://opensearch-cluster-master-headless.suse-private-ai.svc.cluster.local:9200
  - name: ELASTICSEARCH_PASSWORD
    valueFrom:
      secretKeyRef:
        name: opensearch-metrics
        key: password
```

Each profile defines a separate receiver and pipeline (`metrics/milvus`,
`metrics/qdrant`, `metrics/elasticsearch`, `metrics/kubeflow`). They do not
overwrite the base Prometheus scrape list or any `service.extensions` list. Load the base first;
optional profile order then does not matter. The workload profile owns the
combined extension list and retains `health_check`. All 192 supported subsets
(base plus any of the six product/workload profiles, and none/one LiteLLM mode)
are validated with the Collector, including reversed profile order. The
`workload-probes.yaml` OpenSearch **pod health probe** is independent of the
`opensearch.yaml` aggregate metrics input; omit workload probes too if unwanted.

Helm also replaces lists: keep the full desired `command.extraArgs` and
`extraEnvs` lists together in your values file when combining these examples.

Run the composition and no-products regression checks with:

```bash
python3 tests/test_profiles.py --collector /path/to/otelcol-custom
python3 tests/test_database_profiles.py --collector /path/to/otelcol-custom
python3 tests/test_kubeflow.py --collector /path/to/otelcol-custom
python3 tests/test_litellm_auth.py --collector /path/to/otelcol-custom
```

For emulated architecture checks, add `--validation-workers 4` to
`test_profiles.py` to run independent configuration checks concurrently.
The default is one worker; every configuration assertion runs in either mode.

The last command requires Docker and pull access to the pinned SUSE LiteLLM
1.81.13 image. It starts real proxies with authentication on/off, checks rejected
anonymous/wrong-key requests, and verifies exported metrics with/without a key
file. It removes its test containers when finished.

## Associate database client spans with the native service

Load the database profile and set its `*_ASSOCIATE_CLIENT_SPANS=true` variable
after verifying that its Kubernetes Service serves that database in this cluster.
The default is false: profiles also support external targets, custom logical
identities and client traffic forwarded from other clusters. Enabling a guessed
association could join unrelated services. No bundled file edits are required.

| Profile | Opt-in variable | Exact client port |
| --- | --- | --- |
| Milvus | `MILVUS_ASSOCIATE_CLIENT_SPANS` | `MILVUS_CLIENT_PORT=19530` (not metrics port 9091) |
| Qdrant | `QDRANT_ASSOCIATE_CLIENT_SPANS` | `QDRANT_CLIENT_PORT=6333`; set 6334 for gRPC |
| OpenSearch/Elasticsearch | `ELASTICSEARCH_ASSOCIATE_CLIENT_SPANS` | `ELASTICSEARCH_CLIENT_PORT=<ELASTICSEARCH_PORT>` |

For example, with `milvus.yaml` loaded, append these Helm environment entries
to your complete `extraEnvs` list and remove `MILVUS_METRICS_ENDPOINT`:

```yaml
extraEnvs:
  - name: K8S_CLUSTER_NAME
    value: suse-ai
  - name: MILVUS_NAMESPACE
    value: suse-private-ai
  - name: MILVUS_K8S_SERVICE_NAME
    value: milvus
  - name: MILVUS_SERVICE_NAME
    value: milvus
  - name: MILVUS_ASSOCIATE_CLIENT_SPANS
    value: "true"
  - name: MILVUS_CLIENT_PORT
    value: "19530"
```

Only CLIENT spans with the matching normalized DB system, exact
`<K8S_SERVICE_NAME>.<NAMESPACE>.svc.<K8S_CLUSTER_DOMAIN>`, exact port (integer
or decimal string) and resource cluster equal to `K8S_CLUSTER_NAME` receive
`suse.ai.peer.service.name`, `suse.ai.peer.service.namespace` and
`suse.ai.peer.cluster`. All three peer fields must initially be missing or
empty. Legacy endpoint attributes are normalized first. Existing peers and
caller resource identity are preserved.

Short names, IPs, other domains, unknown/wrong ports and other/unknown caller
clusters are not resolved.
Matching happens before the base pipeline's local cluster fallback, so a caller
with a pod UID but no reported cluster remains unresolved.
External endpoints remain excluded unless explicitly asserted local. The profile
must be loaded; enabling an environment flag alone has no effect.
No DNS lookup or topology lookup is used.
The peer name/namespace are the same as the metrics' native service identity.
For Elasticsearch use `ELASTICSEARCH_SYSTEM=elasticsearch` and the appropriate
logical service name.

Resolved calls refresh the native service edge. An old observed database
dependency and its edge expire 15 minutes after the last unresolved call.
Verify the Cluster column, pod UID instances and the caller-to-native-service
edge after generating database traffic. Native service identifiers still omit
cluster, so identical logical service names/namespaces across clusters retain
the companion StackPack's existing limitation.
