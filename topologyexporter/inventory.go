package topologyexporter

import (
	"context"
	"slices"
	"strings"
	"sync"
	"time"

	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/pmetric"
)

// Keep each observed destination until it expires. A conflicting or unresolved
// placement must not inherit a cluster from another point or a previous batch.
type observationKey struct{ urn, domain string }

type observation struct {
	component axesComponent
	lastSeen  time.Time
	timestamp pcommon.Timestamp
}

type factoryInventory struct {
	factoryID   string
	retention   time.Duration
	now         func() time.Time
	waitForBoth bool

	mu      sync.Mutex
	entries map[observationKey]observation

	// Only the periodic loop and the subsequent shutdown flush access this flag.
	published bool
}

func newFactoryInventory(profile *AIFactoryConfig, retention time.Duration) *factoryInventory {
	return &factoryInventory{
		factoryID:   profile.FactoryID,
		waitForBoth: profile.WaitForBoth,
		retention:   retention,
		now:         time.Now,
		entries:     make(map[observationKey]observation),
	}
}

func (inv *factoryInventory) consume(_ context.Context, md pmetric.Metrics) error {
	inv.mu.Lock()
	defer inv.mu.Unlock()

	now := inv.now()
	for _, resource := range md.ResourceMetrics().All() {
		for _, scope := range resource.ScopeMetrics().All() {
			for _, metric := range scope.Metrics().All() {
				inv.observeMetric(metric, now)
			}
		}
	}
	return nil
}

func (inv *factoryInventory) observeMetric(metric pmetric.Metric, now time.Time) {
	switch metric.Name() {
	case "aif_blueprint_info", "aif_workload_info", "aif_component_release_status",
		"aif_evaluation_cases", "aif_evaluation_exact_match_ratio":
	default:
		return
	}

	var points pmetric.NumberDataPointSlice
	switch metric.Type() {
	case pmetric.MetricTypeGauge:
		points = metric.Gauge().DataPoints()
	case pmetric.MetricTypeSum:
		points = metric.Sum().DataPoints()
	default:
		return
	}
	for _, point := range points.All() {
		if point.Flags().NoRecordedValue() || point.ValueType() == pmetric.NumberDataPointValueTypeEmpty {
			continue
		}
		for _, c := range mapPoint(metric.Name(), point.Attributes(), inv.factoryID) {
			key := observationKey{c.ExternalID, c.Data.DomainName}
			prev := inv.entries[key]
			if point.Timestamp() != 0 && point.Timestamp() < prev.timestamp {
				continue
			}
			inv.entries[key] = observation{component: c, lastSeen: now, timestamp: point.Timestamp()}
		}
	}
}

// One locked read captures all batches. Never hold the inventory lock over HTTP.
func (inv *factoryInventory) snapshot() []axesComponent {
	inv.mu.Lock()
	cutoff := inv.now().Add(-inv.retention)
	byID := make(map[string]axesComponent, len(inv.entries))
	for key, entry := range inv.entries {
		if !entry.lastSeen.After(cutoff) {
			delete(inv.entries, key)
			continue
		}
		if _, duplicate := byID[key.urn]; duplicate || key.domain == "" {
			byID[key.urn] = axesComponent{}
			continue
		}
		byID[key.urn] = entry.component
	}
	inv.mu.Unlock()

	components := make([]axesComponent, 0, len(byID))
	for _, c := range byID {
		if c.ExternalID != "" {
			components = append(components, c)
		}
	}
	slices.SortFunc(components, func(a, b axesComponent) int {
		return strings.Compare(a.ExternalID, b.ExternalID)
	})
	return components
}

func (inv *factoryInventory) flush(ctx context.Context, client *receiverClient) error {
	components := inv.snapshot()
	if len(components) == 0 && !inv.published {
		// A cold or unrelated pipeline has no inventory to replace.
		return nil
	}
	if !inv.published && inv.waitForBoth {
		// On a restart, a full snapshot from just the first producer could
		// erase the other producer's inventory before its first batch arrives.
		var factory, evaluation bool
		for _, c := range components {
			factory = factory || strings.HasPrefix(c.ExternalID, "urn:ai-factory:")
			evaluation = evaluation || strings.HasPrefix(c.ExternalID, "urn:ai-evaluation:")
		}
		if !factory || !evaluation {
			return nil
		}
	}
	payload := axesPayload{
		InternalHostname: "aif-axes",
		Topologies: []axesTopology{{
			Instance:      client.instance,
			StartSnapshot: true,
			StopSnapshot:  true,
			Components:    components,
			Relations:     []Relation{},
		}},
	}
	if err := client.post(ctx, payload, len(components), 0); err != nil {
		return err
	}
	// Retry a failed removal next tick. After success, stop sending empty snapshots.
	inv.published = len(components) != 0
	return nil
}
