package topologyexporter

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"slices"
	"sync"
	"testing"
	"time"

	"go.opentelemetry.io/collector/component/componenttest"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/pmetric"
)

func observe(t *testing.T, inv *factoryInventory, batches ...pmetric.Metrics) {
	t.Helper()
	for _, md := range batches {
		if err := inv.consume(t.Context(), md); err != nil {
			t.Fatal(err)
		}
	}
}

func TestAxesProfileIsolation(t *testing.T) {
	factory, set := NewFactory(), exporterSettings()
	cfg := axesConfig("https://example.org")
	if _, err := factory.CreateTraces(t.Context(), set, cfg); err == nil {
		t.Error("metrics profile accepted by trace pipeline")
	}
	cfg.AIFactory = nil
	if _, err := factory.CreateMetrics(t.Context(), set, cfg); err == nil {
		t.Error("metrics enabled without explicit profile")
	}
	for name, change := range map[string]func(*Config){
		"missing factory":  func(cfg *Config) { cfg.AIFactory.FactoryID = "" },
		"missing stream":   func(cfg *Config) { cfg.AIFactory.StreamID = "" },
		"invalid stream":   func(cfg *Config) { cfg.AIFactory.StreamID = "one/two" },
		"legacy cluster":   func(cfg *Config) { cfg.ClusterName = "other" },
		"legacy namespace": func(cfg *Config) { cfg.Namespace = "other" },
		"duplicate path":   func(cfg *Config) { cfg.Endpoint += "/receiver/stsAgent/intake/" },
	} {
		t.Run(name, func(t *testing.T) {
			cfg := axesConfig("https://example.org")
			change(cfg)
			if _, err := factory.CreateMetrics(t.Context(), set, cfg); err == nil {
				t.Fatal("invalid metrics config accepted")
			}
		})
	}
}

func TestAxesSingleWriter(t *testing.T) {
	sink := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
		t.Error("an uninitialized inventory must not send a snapshot")
	}))
	defer sink.Close()
	host := componenttest.NewNopHost()
	first := newTopologyExporter(axesConfig(sink.URL))
	if err := first.start(t.Context(), host); err != nil {
		t.Fatal(err)
	}
	defer first.shutdown(t.Context())
	cfg := axesConfig(sink.URL + "/")
	cfg.AIFactory.FactoryID = "south"
	second := newTopologyExporter(cfg)
	if err := second.start(t.Context(), host); err == nil {
		second.shutdown(t.Context())
		t.Fatal("multiple writers accepted for a single stream")
	}
	cfg.AIFactory.StreamID = "another"
	other := newTopologyExporter(cfg)
	if err := other.start(t.Context(), host); err != nil {
		t.Fatal(err)
	}
	defer other.shutdown(t.Context())
	if err := first.shutdown(t.Context()); err != nil {
		t.Fatal(err)
	}
	restarted := newTopologyExporter(axesConfig(sink.URL))
	if err := restarted.start(t.Context(), host); err != nil {
		t.Fatal(err)
	}
	if err := restarted.shutdown(t.Context()); err != nil {
		t.Fatal(err)
	}
}

func TestAxesRetentionAndRetry(t *testing.T) {
	var mu sync.Mutex
	var counts []int
	sink := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var payload axesPayload
		if err := json.NewDecoder(r.Body).Decode(&payload); err != nil || len(payload.Topologies) != 1 {
			t.Errorf("invalid payload %v", err)
			return
		}
		topology := payload.Topologies[0]
		if !topology.StartSnapshot || !topology.StopSnapshot || topology.Components == nil || topology.Relations == nil || len(topology.Relations) > 0 {
			t.Errorf("invalid snapshot %+v", topology)
		}
		mu.Lock()
		defer mu.Unlock()
		counts = append(counts, len(topology.Components))
		if len(counts) == 4 {
			w.WriteHeader(http.StatusServiceUnavailable)
		}
	}))
	defer sink.Close()
	client := newReceiverClient(sink.URL, "test", Instance{"aifaxes", "inventory-1"}, sink.Client())
	now := time.Unix(100, 0)
	inv := newFactoryInventory(axesConfig("").AIFactory, time.Minute)
	inv.now = func() time.Time { return now }
	flush := func() {
		t.Helper()
		if err := inv.flush(t.Context(), client); err != nil {
			t.Fatal(err)
		}
	}
	flush()
	observe(t, inv, factoryBatch())
	flush()
	observe(t, inv, evaluationBatch())
	flush()
	now = now.Add(30 * time.Second)
	observe(t, inv, evaluationBatch())
	flush()
	now = now.Add(30 * time.Second)
	flush()
	now = now.Add(30 * time.Second)
	if err := inv.flush(t.Context(), client); err == nil {
		t.Fatal("failed empty snapshot lost")
	}
	flush()
	flush()
	mu.Lock()
	defer mu.Unlock()
	if !slices.Equal(counts, []int{11, 11, 5, 0, 0}) {
		t.Fatalf("unexpected snapshot sizes %v", counts)
	}
}

func TestAxesRequiresUnambiguousRelease(t *testing.T) {
	for _, destination := range []string{"", " ", "UnKnoWn", "west"} {
		t.Run(destination, func(t *testing.T) {
			now := time.Unix(100, 0)
			inv := newFactoryInventory(axesConfig("").AIFactory, time.Minute)
			inv.now = func() time.Time { return now }
			point := func(cluster string) pmetric.Metrics {
				md := pmetric.NewMetrics()
				dp := addGauge(md, "aif_component_release_status", map[string]string{
					"factory_id": "north", "workload_uid": "a", "component": "server", "target_cluster_id": "c-a",
					"release_namespace": "ml", "release_name": "worker",
				})
				if cluster != "" {
					dp.Attributes().PutStr("cluster_name", cluster)
				}
				md.ResourceMetrics().At(0).Resource().Attributes().PutStr("k8s.cluster.name", "source")
				return md
			}
			observe(t, inv, point("east"), point("east"))
			if got := inv.snapshot(); len(got) != 1 || got[0].Data.DomainName != "east" {
				t.Fatalf("unique destination lost: %+v", got)
			}
			observe(t, inv, point(destination))
			if got := inv.snapshot(); len(got) != 0 {
				t.Fatalf("ambiguous destination exported: %+v", got)
			}
			now = now.Add(30 * time.Second)
			observe(t, inv, point("west"))
			now = now.Add(30 * time.Second)
			if got := inv.snapshot(); len(got) != 1 || got[0].Data.DomainName != "west" {
				t.Fatalf("unambiguous destination failed to recover: %+v", got)
			}
		})
	}
}

func TestAxesConcurrentRefresh(t *testing.T) {
	inv := newFactoryInventory(axesConfig("").AIFactory, time.Minute)
	factory, evaluation := factoryBatch(), evaluationBatch()
	factory.MarkReadOnly()
	evaluation.MarkReadOnly()
	var wg sync.WaitGroup
	for _, batch := range []pmetric.Metrics{factory, evaluation} {
		wg.Go(func() {
			for range 20 {
				observe(t, inv, batch)
			}
		})
	}
	for range 20 {
		switch n := len(inv.snapshot()); n {
		case 0, 5, 6, 11:
		default:
			t.Errorf("partially consumed batch: %d components", n)
		}
	}
	wg.Wait()
	if n := len(inv.snapshot()); n != 11 {
		t.Fatalf("missing entries: %d", n)
	}
}

func TestAxesLatestNameAndSource(t *testing.T) {
	now := time.Unix(100, 0)
	north := newFactoryInventory(&AIFactoryConfig{FactoryID: "north"}, time.Minute)
	south := newFactoryInventory(&AIFactoryConfig{FactoryID: "south"}, time.Minute)
	north.now = func() time.Time { return now }
	batch := func(name, source string, ts pcommon.Timestamp) pmetric.Metrics {
		md := pmetric.NewMetrics()
		m := md.ResourceMetrics().AppendEmpty().ScopeMetrics().AppendEmpty().Metrics().AppendEmpty()
		m.SetName("aif_workload_info")
		dp := m.SetEmptySum().DataPoints().AppendEmpty()
		dp.Attributes().PutStr("factory_id", source)
		dp.Attributes().PutStr("workload_uid", "shared")
		dp.Attributes().PutStr("workload_name", name)
		dp.SetIntValue(1)
		dp.SetTimestamp(ts)
		return md
	}
	for _, inv := range []*factoryInventory{north, south} {
		observe(t, inv, batch("original", "north", 1), batch("renamed", "north", 3), batch("foreign", "south", 4))
	}
	now = now.Add(40 * time.Second)
	observe(t, north, batch("late", "north", 2), batch("foreign", "south", 5))
	for inv, name := range map[*factoryInventory]string{north: "renamed", south: "foreign"} {
		got := inv.snapshot()
		if len(got) != 1 || got[0].Data.Name != name || got[0].ExternalID != "urn:ai-factory:workload:"+inv.factoryID+":shared" {
			t.Fatalf("inventory %s: %+v", inv.factoryID, got)
		}
	}
	now = now.Add(20 * time.Second)
	if got := north.snapshot(); len(got) != 0 {
		t.Fatalf("late or foreign points extended retention: %+v", got)
	}
}
