package topologyexporter

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"maps"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"go.opentelemetry.io/collector/component"
	"go.opentelemetry.io/collector/component/componenttest"
	"go.opentelemetry.io/collector/exporter"
	"go.opentelemetry.io/collector/pdata/pmetric"
)

func axesConfig(endpoint string) *Config {
	cfg := createDefaultConfig()
	cfg.Endpoint, cfg.APIKey = endpoint, "test-key"
	cfg.AIFactory = &AIFactoryConfig{FactoryID: "north", StreamID: "inventory-1", WaitForBoth: true}
	return cfg
}

func exporterSettings() exporter.Settings {
	return exporter.Settings{
		ID:                component.NewID(NewFactory().Type()),
		TelemetrySettings: componenttest.NewNopTelemetrySettings(),
	}
}

func addGauge(md pmetric.Metrics, metric string, attrs map[string]string) pmetric.NumberDataPoint {
	scope := md.ResourceMetrics().AppendEmpty().ScopeMetrics().AppendEmpty()
	m := scope.Metrics().AppendEmpty()
	m.SetName(metric)
	dp := m.SetEmptyGauge().DataPoints().AppendEmpty()
	dp.SetIntValue(1)
	for k, v := range attrs {
		dp.Attributes().PutStr(k, v)
	}
	return dp
}

func factoryBatch() pmetric.Metrics {
	md := pmetric.NewMetrics()
	addGauge(md, "aif_blueprint_info", map[string]string{
		"factory_id": "north", "blueprint": "runner", "blueprint_version": "1.2", "blueprint_display_name": "Test runner",
	})
	addGauge(md, "aif_blueprint_info", map[string]string{
		"factory_id": "north", "blueprint": "tracker", "blueprint_version": "2",
	})
	for _, uid := range []string{"a", "b"} {
		addGauge(md, "aif_workload_info", map[string]string{
			"factory_id": "north", "workload_uid": uid, "workload_name": "worker-" + uid, "workload_display_name": "Worker",
		})
		addGauge(md, "aif_component_release_status", map[string]string{
			"factory_id": "north", "workload_uid": uid, "component": "server", "target_cluster_id": "c-" + uid,
			"release_namespace": "ml", "release_name": "worker", "cluster_name": "cluster-" + uid,
		})
	}
	return md
}

func evaluationLabels() map[string]string {
	return map[string]string{
		"factory_id": "north", "workload_uid": "a", "experiment": "quality", "agent": "router", "suite": "routing",
		"baseline_version": "1", "candidate_version": "2", "blueprint": "tracker", "blueprint_version": "2",
	}
}

func evaluationBatch() pmetric.Metrics {
	md := pmetric.NewMetrics()
	attrs := evaluationLabels()
	addGauge(md, "aif_evaluation_cases", attrs).SetIntValue(12)
	for _, rev := range []string{"1", "2"} {
		attrs["agent_version"] = rev
		addGauge(md, "aif_evaluation_exact_match_ratio", attrs).SetDoubleValue(0)
	}
	return md
}

// Run through the registered exporter, including the final flush to the intake.
func exportBatches(t *testing.T, factory, stream string, batches ...pmetric.Metrics) []byte {
	t.Helper()
	bodies := make(chan []byte, 2)
	sink := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.URL.Path != "/base/receiver/stsAgent/intake" ||
			r.URL.RawQuery != "" || r.Header.Get("sts-api-key") != "test-key" || r.Header.Get("Content-Type") != "application/json" {
			t.Error("unexpected intake request")
		}
		body, err := io.ReadAll(r.Body)
		if err != nil {
			t.Error(err)
		}
		bodies <- body
		w.WriteHeader(http.StatusAccepted)
	}))
	defer sink.Close()

	cfg := axesConfig(sink.URL + "/base/")
	cfg.AIFactory.FactoryID, cfg.AIFactory.StreamID = factory, stream
	exp, err := NewFactory().CreateMetrics(t.Context(), exporterSettings(), cfg)
	if err != nil {
		t.Fatal(err)
	}
	if exp.Capabilities().MutatesData {
		t.Fatal("topology must share the OTLP receiver without mutating metrics")
	}
	if err := exp.Start(t.Context(), componenttest.NewNopHost()); err != nil {
		t.Fatal(err)
	}
	defer exp.Shutdown(context.Background())
	for _, md := range batches {
		md.MarkReadOnly()
		if err := exp.ConsumeMetrics(t.Context(), md); err != nil {
			t.Fatal(err)
		}
	}
	if err := exp.Shutdown(t.Context()); err != nil {
		t.Fatal(err)
	}
	if len(bodies) != 1 {
		t.Fatalf("expected one combined snapshot, got %d", len(bodies))
	}
	return <-bodies
}

func TestFactoryMetricsSnapshot(t *testing.T) {
	body := exportBatches(t, "north", "inventory-1", evaluationBatch(), factoryBatch(), evaluationBatch())
	decoder := json.NewDecoder(bytes.NewReader(body))
	decoder.DisallowUnknownFields()
	var payload axesPayload
	if err := decoder.Decode(&payload); err != nil {
		t.Fatal(err)
	}
	if payload.InternalHostname != "aif-axes" || len(payload.Topologies) != 1 {
		t.Fatalf("unexpected envelope: %s", body)
	}
	topo := payload.Topologies[0]
	if topo.Instance != (Instance{"aifaxes", "inventory-1"}) || !topo.StartSnapshot || !topo.StopSnapshot ||
		topo.Relations == nil || len(topo.Relations) != 0 {
		t.Fatalf("unexpected snapshot: %s", body)
	}

	const factoryDomain = "urn:custom:domain:ai-factory"
	const evalDomain = "urn:custom:domain:ai-evaluation"
	want := map[string]axesData{
		"urn:ai-factory:blueprint:north:runner:1.2":                       {"Test runner 1.2", "AI Factory Blueprint", "Blueprints", "urn:stackpack:common:layer:blueprints", "AI Factory", factoryDomain},
		"urn:ai-factory:blueprint:north:tracker:2":                        {"tracker 2", "AI Factory Blueprint", "Blueprints", "urn:stackpack:common:layer:blueprints", "AI Factory", factoryDomain},
		"urn:ai-factory:workload:north:a":                                 {"Worker", "AI Workload", "Workloads", "urn:custom:layer:aif-workloads", "AI Factory", factoryDomain},
		"urn:ai-factory:workload:north:b":                                 {"Worker", "AI Workload", "Workloads", "urn:custom:layer:aif-workloads", "AI Factory", factoryDomain},
		"urn:ai-factory:placement:north:a:server:c-a":                     {"ml/worker", "AI Workload component", "Releases", "urn:custom:layer:aif-releases", "cluster-a", ""},
		"urn:ai-factory:placement:north:b:server:c-b":                     {"ml/worker", "AI Workload component", "Releases", "urn:custom:layer:aif-releases", "cluster-b", ""},
		"urn:ai-evaluation:experiment:north:a:quality":                    {"quality", "MLflow Experiment", "Experiments", "urn:custom:layer:aif-experiments", "AI Evaluation", evalDomain},
		"urn:ai-evaluation:suite:north:a:quality:routing":                 {"routing", "Evaluation Suite", "Test Suites", "urn:custom:layer:aif-test-suites", "AI Evaluation", evalDomain},
		"urn:ai-evaluation:version:north:a:quality:router:1":              {"router 1", "Evaluated Agent Version", "Agent Versions", "urn:custom:layer:aif-agent-versions", "AI Evaluation", evalDomain},
		"urn:ai-evaluation:version:north:a:quality:router:2":              {"router 2", "Evaluated Agent Version", "Agent Versions", "urn:custom:layer:aif-agent-versions", "AI Evaluation", evalDomain},
		"urn:ai-evaluation:comparison:north:a:quality:routing:router:1:2": {"router · 1 vs 2", "Evaluation Comparison", "Evaluations", "urn:custom:layer:aif-evaluations", "AI Evaluation", evalDomain},
	}
	if len(topo.Components) != len(want) || bytes.Count(body, []byte(`"domainIdentifier"`)) != 9 {
		t.Fatalf("unexpected components: %s", body)
	}
	for i, c := range topo.Components {
		if c.Data != want[c.ExternalID] || c.Type.Name != c.Data.TypeName {
			t.Errorf("unexpected component: %+v", c)
		}
		if i > 0 && topo.Components[i-1].ExternalID >= c.ExternalID {
			t.Errorf("duplicate or unsorted identity %s", c.ExternalID)
		}
	}
}

func TestAxesFiltersAndEscaping(t *testing.T) {
	md := pmetric.NewMetrics()
	for _, key := range []string{"factory_id", "workload_uid", "experiment", "suite", "agent", "baseline_version", "candidate_version", "blueprint", "blueprint_version"} {
		attrs := evaluationLabels()
		delete(attrs, key)
		addGauge(md, "aif_evaluation_cases", attrs)
	}
	attrs := evaluationLabels()
	attrs["agent_version"] = "3"
	addGauge(md, "aif_evaluation_exact_match_ratio", attrs)
	attrs["baseline_version"] = attrs["candidate_version"]
	addGauge(md, "aif_evaluation_cases", attrs)
	addGauge(md, "aif_evaluation_cases", evaluationLabels()).Attributes().PutInt("experiment", 1)
	stale := addGauge(md, "aif_evaluation_cases", evaluationLabels())
	stale.SetFlags(stale.Flags().WithNoRecordedValue(true))
	addGauge(md, "aif_evaluation_tracker_info", evaluationLabels())
	foreign := maps.Clone(attrs)
	foreign["factory_id"] = "south"
	addGauge(md, "aif_blueprint_info", foreign)
	addGauge(md, "aif_workload_info", map[string]string{"factory_id": "north", "workload_uid": "x%3A:y/z", "workload_name": "plain"})
	inv := newFactoryInventory(axesConfig("").AIFactory, time.Minute)
	if err := inv.consume(t.Context(), md); err != nil {
		t.Fatal(err)
	}
	got := inv.snapshot()
	if len(got) != 1 || got[0].ExternalID != "urn:ai-factory:workload:north:x%253A%3Ay%2Fz" || got[0].Data.Name != "plain" {
		t.Fatalf("unexpected components %+v", got)
	}
}
