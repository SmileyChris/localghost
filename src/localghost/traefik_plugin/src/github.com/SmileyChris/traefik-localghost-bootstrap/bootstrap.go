// Package traefik_localghost_bootstrap creates the local certificate authority
// from within Traefik, which can run this without a Go toolchain. It is loaded
// only by bootstrap.sh, never by the hub.
package traefik_localghost_bootstrap

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"

	localghostca "github.com/SmileyChris/traefik-localghost-ca"
)

type Config struct {
	RootPath   string `json:"rootPath,omitempty"`
	SignerPath string `json:"signerPath,omitempty"`
	Suffix     string `json:"suffix,omitempty"`
	// ResultPath gets the public root once the authority is there.
	ResultPath string `json:"resultPath,omitempty"`
}

func CreateConfig() *Config { return &Config{} }

type Provider struct{}

// New does all of the work and always fails, because that ends Traefik.
func New(_ context.Context, config *Config, _ string) (*Provider, error) {
	ca, err := localghostca.BootstrapCAForSuffix(config.RootPath, config.SignerPath, config.Suffix)
	if err == nil {
		err = os.WriteFile(config.ResultPath, ca.PublicCertificatePEM(), 0600)
	}
	if err != nil {
		fmt.Fprintf(os.Stderr, "bootstrap failed: %v\n", err)
		return nil, err
	}
	fmt.Fprintf(os.Stderr, "bootstrap complete (root %s, intermediate %s)\n", ca.Fingerprint(), ca.IntermediateFingerprint())
	return nil, errors.New("nothing left to do")
}

func (p *Provider) Init() error                           { return nil }
func (p *Provider) Provide(_ chan<- json.Marshaler) error { return nil }
func (p *Provider) Stop() error                           { return nil }
