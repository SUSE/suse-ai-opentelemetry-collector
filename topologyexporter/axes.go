package topologyexporter

import (
	"strings"

	"go.opentelemetry.io/collector/pdata/pcommon"
)

// The axes sync merges on externalId and can override the OTel name and type.
// Keep its wire contract separate from the trace exporter's product metadata.
type axesPayload struct {
	InternalHostname string         `json:"internalHostname"`
	Topologies       []axesTopology `json:"topologies"`
}

type axesTopology struct {
	Instance      Instance        `json:"instance"`
	StartSnapshot bool            `json:"start_snapshot"`
	StopSnapshot  bool            `json:"stop_snapshot"`
	Components    []axesComponent `json:"components"`
	Relations     []Relation      `json:"relations"`
}

type axesComponent struct {
	ExternalID string   `json:"externalId"`
	Type       Type     `json:"type"`
	Data       axesData `json:"data"`
}

type axesData struct {
	Name             string `json:"name"`
	TypeName         string `json:"typeName"`
	LayerName        string `json:"layerName"`
	LayerIdentifier  string `json:"layerIdentifier"`
	DomainName       string `json:"domainName"`
	DomainIdentifier string `json:"domainIdentifier,omitempty"`
}

type axesMapping struct {
	prefix, typeName, layer, layerID string
}

var (
	blueprint  = axesMapping{"urn:ai-factory:blueprint", "AI Factory Blueprint", "Blueprints", "urn:stackpack:common:layer:blueprints"}
	workload   = axesMapping{"urn:ai-factory:workload", "AI Workload", "Workloads", "urn:custom:layer:aif-workloads"}
	placement  = axesMapping{"urn:ai-factory:placement", "AI Workload component", "Releases", "urn:custom:layer:aif-releases"}
	experiment = axesMapping{"urn:ai-evaluation:experiment", "MLflow Experiment", "Experiments", "urn:custom:layer:aif-experiments"}
	suite      = axesMapping{"urn:ai-evaluation:suite", "Evaluation Suite", "Test Suites", "urn:custom:layer:aif-test-suites"}
	version    = axesMapping{"urn:ai-evaluation:version", "Evaluated Agent Version", "Agent Versions", "urn:custom:layer:aif-agent-versions"}
	comparison = axesMapping{"urn:ai-evaluation:comparison", "Evaluation Comparison", "Evaluations", "urn:custom:layer:aif-evaluations"}

	// The OTel mappings escape exactly these three characters in each URN segment.
	escapeSegment = strings.NewReplacer("%", "%25", ":", "%3A", "/", "%2F")
)

func (m axesMapping) component(name string, segments ...string) axesComponent {
	for i, s := range segments {
		segments[i] = escapeSegment.Replace(s)
	}
	data := axesData{Name: name, TypeName: m.typeName, LayerName: m.layer, LayerIdentifier: m.layerID}
	switch m {
	case blueprint, workload:
		data.DomainName, data.DomainIdentifier = "AI Factory", "urn:custom:domain:ai-factory"
	case placement:
		// Releases use the native target cluster domain, resolved from the point.
	default:
		data.DomainName, data.DomainIdentifier = "AI Evaluation", "urn:custom:domain:ai-evaluation"
	}
	return axesComponent{ExternalID: m.prefix + ":" + strings.Join(segments, ":"), Type: Type{Name: m.typeName}, Data: data}
}

func label(attrs pcommon.Map, key string) string {
	v, ok := attrs.Get(key)
	if !ok || v.Type() != pcommon.ValueTypeStr || strings.TrimSpace(v.Str()) == "" {
		return ""
	}
	return v.Str()
}

func displayName(attrs pcommon.Map, key, fallback string) string {
	if name := label(attrs, key); name != "" {
		return name
	}
	return fallback
}

func mapPoint(metric string, attrs pcommon.Map, factory string) []axesComponent {
	if label(attrs, "factory_id") != factory {
		return nil
	}
	uid := label(attrs, "workload_uid")
	switch metric {
	case "aif_blueprint_info":
		id, rev := label(attrs, "blueprint"), label(attrs, "blueprint_version")
		if id == "" || rev == "" {
			return nil
		}
		name := displayName(attrs, "blueprint_display_name", id) + " " + rev
		return []axesComponent{blueprint.component(name, factory, id, rev)}
	case "aif_workload_info":
		name := label(attrs, "workload_name")
		if uid == "" || name == "" {
			return nil
		}
		return []axesComponent{workload.component(displayName(attrs, "workload_display_name", name), factory, uid)}
	case "aif_component_release_status":
		component, target := label(attrs, "component"), label(attrs, "target_cluster_id")
		ns, release := label(attrs, "release_namespace"), label(attrs, "release_name")
		if uid == "" || component == "" || target == "" || ns == "" || release == "" {
			return nil
		}
		c := placement.component(ns+"/"+release, factory, uid, component, target)
		cluster := strings.TrimSpace(label(attrs, "cluster_name"))
		if !strings.EqualFold(cluster, "unknown") {
			c.Data.DomainName = cluster
		}
		return []axesComponent{c}
	case "aif_evaluation_cases", "aif_evaluation_exact_match_ratio":
		exp, tests, agent := label(attrs, "experiment"), label(attrs, "suite"), label(attrs, "agent")
		base, candidate := label(attrs, "baseline_version"), label(attrs, "candidate_version")
		if uid == "" || exp == "" || tests == "" || agent == "" || base == "" || candidate == "" || base == candidate ||
			label(attrs, "blueprint") == "" || label(attrs, "blueprint_version") == "" {
			return nil
		}
		if metric == "aif_evaluation_cases" {
			return []axesComponent{
				experiment.component(exp, factory, uid, exp),
				suite.component(tests, factory, uid, exp, tests),
				comparison.component(agent+" · "+base+" vs "+candidate, factory, uid, exp, tests, agent, base, candidate),
			}
		}
		rev := label(attrs, "agent_version")
		if rev == base || rev == candidate {
			return []axesComponent{version.component(agent+" "+rev, factory, uid, exp, agent, rev)}
		}
	}
	return nil
}
