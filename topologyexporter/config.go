package topologyexporter

import (
	"errors"
	"net/url"
	"regexp"
	"strings"
	"time"

	"go.opentelemetry.io/collector/config/configopaque"
	"go.opentelemetry.io/collector/config/configtls"
)

type Config struct {
	TLS           configtls.ClientConfig `mapstructure:"tls"`
	Endpoint      string                 `mapstructure:"endpoint"`
	APIKey        configopaque.String    `mapstructure:"api_key"`
	Timeout       time.Duration          `mapstructure:"timeout"`
	FlushInterval time.Duration          `mapstructure:"flush_interval"`
	Retention     time.Duration          `mapstructure:"retention"`
	AIFactory     *AIFactoryConfig       `mapstructure:"ai_factory"`
	Namespace     string                 `mapstructure:"namespace"`
	// ClusterName is attached to every product component as a k8s.cluster.name
	// metadata label. It is intentionally NOT part of the component URN, so the
	// same product observed on different clusters still aggregates into a single
	// component (matching the OpenTelemetry stackpack model).
	ClusterName string `mapstructure:"cluster_name"`
}

// AIFactoryConfig binds one metric inventory to one aifaxes snapshot stream.
type AIFactoryConfig struct {
	FactoryID   string `mapstructure:"factory_id"`
	StreamID    string `mapstructure:"stream_id"`
	WaitForBoth bool   `mapstructure:"wait_for_both"`
}

var streamIDPattern = regexp.MustCompile(`^[a-z0-9][a-z0-9-]*$`)

func createDefaultConfig() *Config {
	return &Config{
		Timeout:       10 * time.Second,
		FlushInterval: 60 * time.Second,
		Retention:     15 * time.Minute,
	}
}

func (cfg *Config) Validate() error {
	if cfg.Endpoint == "" {
		return errors.New("endpoint is required")
	}
	endpoint, err := url.Parse(cfg.Endpoint)
	if err != nil || endpoint.Hostname() == "" || (endpoint.Scheme != "http" && endpoint.Scheme != "https") ||
		endpoint.User != nil || endpoint.RawQuery != "" || endpoint.ForceQuery || strings.Contains(cfg.Endpoint, "#") {
		return errors.New("endpoint must be an absolute HTTP(S) URL without credentials, query parameters, or a fragment")
	}
	if cfg.APIKey == "" {
		return errors.New("api_key is required")
	}
	if cfg.Timeout <= 0 {
		return errors.New("timeout must be positive")
	}
	if cfg.FlushInterval < 10*time.Second {
		return errors.New("flush_interval must be >= 10s")
	}
	if cfg.Retention < cfg.FlushInterval {
		return errors.New("retention must be >= flush_interval")
	}
	if profile := cfg.AIFactory; profile != nil {
		if strings.TrimSpace(profile.FactoryID) == "" || strings.TrimSpace(profile.FactoryID) != profile.FactoryID {
			return errors.New("ai_factory.factory_id must be a nonempty factory_id without surrounding whitespace")
		}
		if !streamIDPattern.MatchString(profile.StreamID) {
			return errors.New("ai_factory.stream_id must match [a-z0-9][a-z0-9-]*")
		}
		if cfg.Namespace != "" || cfg.ClusterName != "" {
			return errors.New("namespace and cluster_name are trace options and cannot be used with ai_factory")
		}
		if strings.HasSuffix(strings.TrimRight(endpoint.Path, "/"), "/"+receiverEndpoint) {
			return errors.New("endpoint must be the base URL before /" + receiverEndpoint)
		}
	}
	return nil
}
