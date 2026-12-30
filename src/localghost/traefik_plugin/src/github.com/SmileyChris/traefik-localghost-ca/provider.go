// Package traefik_localghost_ca implements a Traefik provider plugin that
// supplies locally trusted TLS certificates for .localhost development domains.
package traefik_localghost_ca

import (
	"bufio"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	baselineKey           = "baseline"
	maxProjects           = 100
	maxActiveCertificates = 256

	// Compose starts and stops several containers together.
	settleTime = 50 * time.Millisecond
	// How often to look without a reason, in seconds: for certificates to
	// renew, and for anything that Docker didn't tell of.
	lookEvery = 60
)

type Config struct {
	DockerEndpoint string `json:"dockerEndpoint,omitempty"`
	Network        string `json:"network,omitempty"`
	StoragePath    string `json:"storagePath,omitempty"`
	// PollInterval is how often to see whether RegistryPath changed. Docker
	// tells of its own changes, and is asked this often only while its events
	// can't be followed.
	PollInterval string `json:"pollInterval,omitempty"`
	DomainSuffix string `json:"domainSuffix,omitempty"`
	LeafLifetime string `json:"leafLifetime,omitempty"`
	RenewBefore  string `json:"renewBefore,omitempty"`
	// RegistryPath points at the localghost CLI's ghost-page registry.
	// Hostnames remembered there keep their certificates after their
	// containers stop, so ghost pages serve warning-free over HTTPS.
	// Empty disables the lookup.
	RegistryPath string `json:"registryPath,omitempty"`
	// Mode is "tls" (the default) or "http". In HTTP mode the provider never
	// touches a signer: it only mirrors plain routers onto DomainSuffix and
	// publishes no certificates. localghost uses it for tailnet suffixes that
	// name a public TLD, where a name-constrained root would still be able to
	// impersonate real websites.
	Mode string `json:"mode,omitempty"`
}

func CreateConfig() *Config {
	return &Config{
		DockerEndpoint: "unix:///var/run/docker.sock",
		Network:        "localghost-https-poc",
		StoragePath:    "/var/lib/localghost-ca",
		PollInterval:   "1s",
		DomainSuffix:   "localhost",
		LeafLifetime:   "24h",
		RenewBefore:    "6h",
	}
}

type projectCert struct {
	certPEM   []byte
	keyPEM    []byte
	domains   []string
	notBefore time.Time
	expires   time.Time
}

type certSpec struct {
	key     string
	kind    string
	name    string
	domains []string
	dir     string
}

type Provider struct {
	name           string
	pollInterval   time.Duration
	leafLifetime   time.Duration
	renewBefore    time.Duration
	dockerEndpoint string
	network        string
	storagePath    string
	domainSuffix   string
	registryPath   string
	httpOnly       bool

	dockerClient   *DockerClient
	listContainers func(context.Context) ([]ContainerInfo, error) // test override; nil in Traefik/Yaegi
	ca             *CertificateAuthority
	baseline       *projectCert
	storedCerts    map[string]*projectCert
	activeCerts    map[string]*projectCert
	lastSnapshot   []byte
	dockerLost     bool

	// The last look that got an answer: when it was, by the clock on the wall,
	// and how old the registry was then.
	lookedAt     int64
	registrySeen int64

	mu        sync.Mutex
	following bool // Docker is telling of its changes
	cancel    func()
}

func New(_ context.Context, config *Config, name string) (*Provider, error) {
	pi, err := time.ParseDuration(config.PollInterval)
	if err != nil {
		return nil, fmt.Errorf("invalid pollInterval %q: %w", config.PollInterval, err)
	}
	ll, err := time.ParseDuration(config.LeafLifetime)
	if err != nil {
		return nil, fmt.Errorf("invalid leafLifetime %q: %w", config.LeafLifetime, err)
	}
	rbValue := config.RenewBefore
	if rbValue == "" {
		rbValue = "6h"
	}
	rb, err := time.ParseDuration(rbValue)
	if err != nil {
		return nil, fmt.Errorf("invalid renewBefore %q: %w", rbValue, err)
	}
	var httpOnly bool
	switch config.Mode {
	case "", "tls":
	case "http":
		httpOnly = true
	default:
		return nil, fmt.Errorf("invalid mode %q: expected \"tls\" or \"http\"", config.Mode)
	}
	return &Provider{
		name: name, pollInterval: pi, leafLifetime: ll, renewBefore: rb,
		dockerEndpoint: config.DockerEndpoint, network: config.Network,
		storagePath: config.StoragePath, domainSuffix: config.DomainSuffix,
		registryPath: config.RegistryPath, httpOnly: httpOnly,
		storedCerts: make(map[string]*projectCert), activeCerts: make(map[string]*projectCert),
	}, nil
}

func (p *Provider) Init() error {
	if p.pollInterval < 100*time.Millisecond {
		return fmt.Errorf("pollInterval %v is below minimum 100ms", p.pollInterval)
	}
	if p.leafLifetime < time.Hour || p.leafLifetime > 720*time.Hour {
		return fmt.Errorf("leafLifetime %v is outside allowed range [1h, 720h]", p.leafLifetime)
	}
	if p.renewBefore <= 0 || p.renewBefore >= p.leafLifetime {
		return fmt.Errorf("renewBefore must be greater than zero and less than leafLifetime")
	}
	if !ValidateProjectName(p.domainSuffix) {
		return fmt.Errorf("domainSuffix must be one lowercase DNS label, got %q", p.domainSuffix)
	}
	if p.storagePath == "" && !p.httpOnly {
		return fmt.Errorf("storagePath must not be empty")
	}
	if !strings.HasPrefix(p.dockerEndpoint, "unix://") {
		return fmt.Errorf("dockerEndpoint must be a unix:// URI, got %q", p.dockerEndpoint)
	}
	if p.network == "" {
		return fmt.Errorf("network must not be empty")
	}

	client, err := NewDockerClient(p.dockerEndpoint, p.network)
	if err != nil {
		return fmt.Errorf("creating Docker client: %w", err)
	}
	// Keep the concrete client. Assigning it to an interpreted interface field
	// triggers a reflect.Set panic in Traefik's Yaegi runtime.
	p.dockerClient = client

	if p.httpOnly {
		fmt.Fprintf(os.Stderr, "localghostCA[%s]: initialized in HTTP mode (mirroring routers onto .%s, no certificates)\n", p.name, p.domainSuffix)
		return nil
	}
	if err := validateStorageDirectory(p.storagePath); err != nil {
		return err
	}
	ca, err := LoadSignerCAForSuffix(p.storagePath, p.domainSuffix)
	if err != nil {
		return fmt.Errorf("loading bootstrapped signer: %w", err)
	}
	p.ca = ca

	if err := p.loadStoredCertificates(); err != nil {
		return fmt.Errorf("validating stored certificates: %w", err)
	}
	if err := p.ensureBaseline(false); err != nil {
		return fmt.Errorf("ensuring baseline certificate: %w", err)
	}
	fmt.Fprintf(os.Stderr, "localghostCA[%s]: initialized (CA fingerprint: %s)\n", p.name, p.ca.Fingerprint())
	return nil
}

func (p *Provider) Provide(cfgChan chan<- json.Marshaler) error {
	ctx, cancel := context.WithCancel(context.Background())
	p.cancel = cancel
	go p.loop(ctx, cfgChan)
	return nil
}

func (p *Provider) Stop() error {
	if p.cancel != nil {
		p.cancel()
	}
	return nil
}

func (p *Provider) loop(ctx context.Context, cfgChan chan<- json.Marshaler) {
	changed := make(chan struct{}, 1)
	go p.follow(ctx, changed)
	p.publish(ctx, cfgChan)
	ticker := time.NewTicker(p.pollInterval)
	defer ticker.Stop()
	again := false
	for {
		select {
		case <-changed:
			time.Sleep(settleTime)
			p.publish(ctx, cfgChan)
			// Docker tells that a container joined a network before its list
			// says so.
			again = true
			ticker.Reset(p.pollInterval)
		case <-ticker.C:
			if again || p.due() {
				again = false
				p.publish(ctx, cfgChan)
			}
		case <-ctx.Done():
			return
		}
	}
}

// follow has the loop look at every change that Docker tells of.
func (p *Provider) follow(ctx context.Context, changed chan struct{}) {
	failed := false
	for ctx.Err() == nil {
		events, err := p.dockerClient.Changes(ctx)
		if err == nil {
			if failed {
				fmt.Fprintf(os.Stderr, "localghostCA[%s]: following Docker's events again\n", p.name)
				failed = false
			}
			p.setFollowing(true)
			reader := bufio.NewReader(events)
			for err == nil {
				// Once before the first event: for what changed until now.
				select {
				case changed <- struct{}{}:
				default:
				}
				_, err = reader.ReadBytes('\n')
			}
			p.setFollowing(false)
			events.Close()
		} else if !failed && ctx.Err() == nil {
			fmt.Fprintf(os.Stderr, "localghostCA[%s]: can't follow Docker's events: %v; asking every %v instead\n", p.name, err, p.pollInterval)
			failed = true
		}
		time.Sleep(time.Second)
	}
}

func (p *Provider) setFollowing(following bool) {
	p.mu.Lock()
	p.following = following
	p.mu.Unlock()
}

// due reports whether there may be something new that nobody told of.
func (p *Provider) due() bool {
	p.mu.Lock()
	following := p.following
	p.mu.Unlock()
	since := time.Now().Unix() - p.lookedAt
	return !following || since < 0 || since >= lookEvery || p.registryAge() != p.registrySeen
}

// registryAge changes with each hostname that is remembered or forgotten, since
// the localghost CLI replaces files and never writes into one.
func (p *Provider) registryAge() int64 {
	if p.registryPath == "" {
		return 0
	}
	info, err := os.Stat(p.registryPath)
	if err != nil {
		return 0
	}
	return info.ModTime().UnixNano()
}

func validateStorageDirectory(path string) error {
	if err := validateManagedDir(path); err != nil {
		return fmt.Errorf("checking signer storage directory: %w", err)
	}
	return nil
}

func (p *Provider) discoverContainers(ctx context.Context) ([]ContainerInfo, error) {
	if p.listContainers != nil {
		return p.listContainers(ctx)
	}
	return p.dockerClient.ListOptedInContainers(ctx)
}

func (p *Provider) publish(ctx context.Context, cfgChan chan<- json.Marshaler) {
	registry := p.registryAge()
	containers, err := p.discoverContainers(ctx)
	if err != nil {
		p.lookedAt = 0
		p.mu.Lock()
		if !p.dockerLost {
			fmt.Fprintf(os.Stderr, "localghostCA[%s]: Docker discovery lost: %v; retaining last snapshot\n", p.name, err)
			p.dockerLost = true
		}
		p.mu.Unlock()
		return
	}
	// Two statements: Yaegi v0.16.1 sets only the first of two fields.
	p.lookedAt = time.Now().Unix()
	p.registrySeen = registry

	p.mu.Lock()
	if p.dockerLost {
		fmt.Fprintf(os.Stderr, "localghostCA[%s]: Docker discovery recovered\n", p.name)
		p.dockerLost = false
	}

	if !p.httpOnly {
		// Without new certificates the routers still go out, with the last
		// ones: a container just kept off the tailnet must not stay on it.
		if err := p.refreshCertificates(containers); err != nil {
			fmt.Fprintf(os.Stderr, "localghostCA[%s]: %v; retaining last certificates\n", p.name, err)
			p.lookedAt = 0
		}
	}
	payload := &tlsPayload{certs: p.buildSnapshot(), routers: p.mirroredRouters(containers)}
	snapshot, err := payload.MarshalJSON()
	if err != nil {
		fmt.Fprintf(os.Stderr, "localghostCA[%s]: snapshot encoding failed: %v; retaining last snapshot\n", p.name, err)
		p.mu.Unlock()
		return
	}
	if string(snapshot) == string(p.lastSnapshot) {
		p.mu.Unlock()
		return
	}
	p.lastSnapshot = snapshot
	p.mu.Unlock()

	fmt.Fprintf(os.Stderr, "localghostCA[%s]: publishing complete snapshot (%d certificates, %d routers)\n", p.name, len(payload.certs), len(payload.routers))
	if ctx.Err() != nil {
		return
	}
	// A select between this interpreted json.Marshaler value and ctx.Done()
	// panics in Yaegi v0.16.1. Keep the send outside p.mu and check
	// cancellation immediately before it.
	cfgChan <- payload
}

// refreshCertificates makes the active certificates match the containers, or
// leaves them as they were.
func (p *Provider) refreshCertificates(containers []ContainerInfo) error {
	if err := p.ensureBaseline(true); err != nil {
		return fmt.Errorf("baseline renewal failed: %w", err)
	}
	desired, err := p.desiredSpecs(containers)
	if err != nil {
		return fmt.Errorf("discovery rejected: %w", err)
	}
	newActive := make(map[string]*projectCert, len(desired))
	for _, spec := range desired {
		cert, err := p.ensureSpec(spec, true)
		if err != nil {
			return fmt.Errorf("certificate update failed for %s %q: %w", spec.kind, spec.name, err)
		}
		newActive[spec.key] = cert
	}
	for key := range p.activeCerts {
		if _, ok := newActive[key]; !ok {
			fmt.Fprintf(os.Stderr, "localghostCA[%s]: removed %s from active snapshot\n", p.name, key)
		}
	}
	p.activeCerts = newActive
	return nil
}

func (p *Provider) desiredSpecs(containers []ContainerInfo) ([]certSpec, error) {
	byKey := make(map[string]certSpec)
	claimed := make(map[string]struct{})
	projects := make(map[string]struct{})
	metadata := make(map[string]struct{})
	for _, c := range containers {
		if c.ProjectName != "" {
			projects[c.ProjectName] = struct{}{}
		}
		for _, domain := range c.MetadataDomains {
			if p.domainSuffix != "localhost" {
				domain = strings.TrimSuffix(domain, ".localhost") + "." + p.domainSuffix
			}
			metadata[domain] = struct{}{}
		}
	}
	if len(projects) > maxProjects {
		return nil, fmt.Errorf("discovered %d projects, maximum is %d", len(projects), maxProjects)
	}
	projectNames := sortedSetKeys(projects)
	for _, project := range projectNames {
		spec := p.projectSpec(project)
		byKey[spec.key] = spec
		for _, domain := range spec.domains {
			claimed[domain] = struct{}{}
		}
	}
	for _, domain := range sortedSetKeys(metadata) {
		if _, duplicate := claimed[domain]; duplicate {
			continue
		}
		spec := p.metadataSpec(domain)
		byKey[spec.key] = spec
		claimed[domain] = struct{}{}
	}
	// Registry hostnames are best-effort: running containers always win the
	// certificate budget, and an oversized registry never fails the publish.
	for _, domain := range p.registryDomains() {
		if _, duplicate := claimed[domain]; duplicate {
			continue
		}
		if len(byKey) >= maxActiveCertificates {
			fmt.Fprintf(os.Stderr,
				"localghostCA[%s]: certificate limit reached; skipping remaining registry hostnames\n",
				p.name)
			break
		}
		spec := p.metadataSpec(domain)
		byKey[spec.key] = spec
		claimed[domain] = struct{}{}
	}
	keys := make([]string, 0, len(byKey))
	for key := range byKey {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	if len(keys) > maxActiveCertificates {
		return nil, fmt.Errorf("discovered %d certificates, maximum is %d", len(keys), maxActiveCertificates)
	}
	result := make([]certSpec, 0, len(keys))
	for _, key := range keys {
		result = append(result, byKey[key])
	}
	return result, nil
}

// registryDomains returns hostnames remembered by the localghost CLI so
// their certificates outlive the containers that first claimed them.
// Entries share the ghost-page registry's JSON shape; invalid or
// unreadable files are skipped, and a missing registry is not an error.
func (p *Provider) registryDomains() []string {
	if p.registryPath == "" {
		return nil
	}
	paths, err := filepath.Glob(filepath.Join(p.registryPath, "*.json"))
	if err != nil {
		return nil
	}
	seen := make(map[string]struct{})
	for _, path := range paths {
		payload, err := os.ReadFile(path)
		if err != nil {
			continue
		}
		var e struct {
			Hostname string `json:"hostname"`
		}
		if err := json.Unmarshal(payload, &e); err != nil {
			continue
		}
		if ValidateMetadataDomain(e.Hostname) != nil {
			continue
		}
		domain := e.Hostname
		if p.domainSuffix != "localhost" {
			domain = strings.TrimSuffix(domain, ".localhost") + "." + p.domainSuffix
		}
		seen[domain] = struct{}{}
	}
	return sortedSetKeys(seen)
}

func sortedSetKeys(values map[string]struct{}) []string {
	keys := make([]string, 0, len(values))
	for key := range values {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	return keys
}

func (p *Provider) projectSpec(project string) certSpec {
	return certSpec{key: "project:" + project, kind: "project", name: project,
		domains: ProjectDomainsForSuffix(project, p.domainSuffix), dir: filepath.Join(p.storagePath, "projects", project)}
}

func (p *Provider) metadataSpec(domain string) certSpec {
	digest := sha256.Sum256([]byte(domain))
	id := hex.EncodeToString(digest[:])
	return certSpec{key: "metadata:" + id, kind: "metadata", name: domain,
		domains: []string{domain}, dir: filepath.Join(p.storagePath, "metadata", id)}
}

func (p *Provider) ensureBaseline(runtime bool) error {
	spec := certSpec{key: baselineKey, kind: "baseline", name: "baseline",
		domains: []string{p.domainSuffix, "traefik." + p.domainSuffix}, dir: filepath.Join(p.storagePath, "baseline")}
	cert, err := p.ensureSpec(spec, runtime)
	if err == nil {
		p.baseline = cert
	}
	return err
}

func (p *Provider) ensureSpec(spec certSpec, runtime bool) (*projectCert, error) {
	cert := p.storedCerts[spec.key]
	now := time.Now()
	if cert != nil && !now.Before(cert.notBefore) && cert.expires.Sub(now) > p.renewBefore {
		return cert, nil
	}
	action := "issued"
	if cert != nil {
		action = "renewed"
	}
	newCert, err := p.issueAndPersist(spec)
	if err != nil {
		return nil, err
	}
	p.storedCerts[spec.key] = newCert
	fmt.Fprintf(os.Stderr, "localghostCA[%s]: %s %s certificate SANs=%v expires=%s\n",
		p.name, action, spec.kind, spec.domains, newCert.expires.UTC().Format(time.RFC3339))
	_ = runtime // distinguishes the call site for readability; persistence is identical.
	return newCert, nil
}

func (p *Provider) issueAndPersist(spec certSpec) (*projectCert, error) {
	certPEM, keyPEM, err := p.ca.IssueLeaf(spec.domains, p.leafLifetime)
	if err != nil {
		return nil, fmt.Errorf("issuing leaf: %w", err)
	}
	cert, err := p.ca.ValidateLeafPair(certPEM, keyPEM, spec.domains)
	if err != nil {
		return nil, fmt.Errorf("validating newly issued leaf: %w", err)
	}
	if err := ensureSecureDir(spec.dir, 0700); err != nil {
		return nil, fmt.Errorf("creating certificate directory: %w", err)
	}
	if spec.kind == "metadata" {
		domainPath := filepath.Join(spec.dir, "domain")
		if existing, readErr := readRegularFile(domainPath, 4096); readErr == nil {
			if string(existing) != spec.name+"\n" {
				return nil, fmt.Errorf("metadata identity mismatch")
			}
		} else if os.IsNotExist(readErr) {
			if err := atomicWrite(domainPath, []byte(spec.name+"\n"), 0600); err != nil {
				return nil, fmt.Errorf("writing metadata identity: %w", err)
			}
		} else {
			return nil, fmt.Errorf("reading metadata identity: %w", readErr)
		}
	}
	validate := func(pair *pairData) error {
		_, err := p.ca.ValidateLeafPair(pair.cert, pair.key, spec.domains)
		return err
	}
	pair, err := commitVersionedPair(spec.dir, "leaf.pem", "leaf-key.pem", certPEM, keyPEM, 0644, 0600, validate, nil)
	if err != nil {
		return nil, fmt.Errorf("committing leaf pair: %w", err)
	}
	return &projectCert{certPEM: pair.cert, keyPEM: pair.key, domains: append([]string(nil), spec.domains...), notBefore: cert.NotBefore, expires: cert.NotAfter}, nil
}

func (p *Provider) loadStoredCertificates() error {
	baseline := certSpec{key: baselineKey, kind: "baseline", name: "baseline",
		domains: []string{p.domainSuffix, "traefik." + p.domainSuffix}, dir: filepath.Join(p.storagePath, "baseline")}
	if err := p.loadOptionalSpec(baseline); err != nil {
		return err
	}
	if err := p.loadProjectCertificates(); err != nil {
		return err
	}
	return p.loadMetadataCertificates()
}

func (p *Provider) loadOptionalSpec(spec certSpec) error {
	pair, err := readVersionedPair(spec.dir, "leaf.pem", "leaf-key.pem")
	if err != nil {
		return fmt.Errorf("invalid committed %s state in %s: %w", spec.kind, spec.dir, err)
	}
	if pair == nil {
		return nil
	}
	if err := validatePrivateKeyPermissions(pair.keyPath); err != nil {
		return fmt.Errorf("invalid %s private-key permissions in %s: %w", spec.kind, spec.dir, err)
	}
	cert, err := p.ca.ValidateLeafPair(pair.cert, pair.key, spec.domains)
	if err != nil {
		return fmt.Errorf("invalid %s certificate in %s: %w", spec.kind, spec.dir, err)
	}
	loaded := &projectCert{certPEM: pair.cert, keyPEM: pair.key, domains: append([]string(nil), spec.domains...), notBefore: cert.NotBefore, expires: cert.NotAfter}
	p.storedCerts[spec.key] = loaded
	state := "reused"
	if time.Now().Before(cert.NotBefore) || time.Until(cert.NotAfter) <= p.renewBefore {
		state = "cached renewal-due"
	}
	fmt.Fprintf(os.Stderr, "localghostCA[%s]: %s stored %s certificate SANs=%v expires=%s\n",
		p.name, state, spec.kind, spec.domains, cert.NotAfter.UTC().Format(time.RFC3339))
	return nil
}

func (p *Provider) loadProjectCertificates() error {
	dir := filepath.Join(p.storagePath, "projects")
	if err := validateManagedDir(dir); err != nil {
		if os.IsNotExist(err) {
			return nil
		}
		return fmt.Errorf("invalid projects directory: %w", err)
	}
	entries, err := os.ReadDir(dir)
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("reading projects directory: %w", err)
	}
	for _, entry := range entries {
		if !entry.IsDir() || !ValidateProjectName(entry.Name()) {
			return fmt.Errorf("unexpected project certificate entry %q", entry.Name())
		}
		if err := p.loadOptionalSpec(p.projectSpec(entry.Name())); err != nil {
			return err
		}
	}
	return nil
}

func (p *Provider) loadMetadataCertificates() error {
	dir := filepath.Join(p.storagePath, "metadata")
	if err := validateManagedDir(dir); err != nil {
		if os.IsNotExist(err) {
			return nil
		}
		return fmt.Errorf("invalid metadata directory: %w", err)
	}
	entries, err := os.ReadDir(dir)
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("reading metadata directory: %w", err)
	}
	for _, entry := range entries {
		if !entry.IsDir() || len(entry.Name()) != 64 {
			return fmt.Errorf("unexpected metadata certificate entry %q", entry.Name())
		}
		if _, err := hex.DecodeString(entry.Name()); err != nil {
			return fmt.Errorf("invalid metadata certificate key %q", entry.Name())
		}
		domainBytes, err := readRegularFile(filepath.Join(dir, entry.Name(), "domain"), 4096)
		if err != nil {
			return fmt.Errorf("reading metadata identity %q: %w", entry.Name(), err)
		}
		domain := strings.TrimSuffix(string(domainBytes), "\n")
		if err := ValidateMetadataDomainForSuffix(domain, p.domainSuffix); err != nil {
			return fmt.Errorf("invalid stored metadata domain: %w", err)
		}
		spec := p.metadataSpec(domain)
		if filepath.Base(spec.dir) != entry.Name() {
			return fmt.Errorf("metadata certificate key %q does not match domain %q", entry.Name(), domain)
		}
		if err := p.loadOptionalSpec(spec); err != nil {
			return err
		}
	}
	return nil
}

func validatePrivateKeyPermissions(path string) error {
	info, err := os.Lstat(path)
	if err != nil {
		return err
	}
	if info.Mode()&os.ModeSymlink != 0 || !info.Mode().IsRegular() {
		return fmt.Errorf("%s must be a regular file", path)
	}
	if info.Mode().Perm()&0077 != 0 {
		return fmt.Errorf("%s must not be accessible by group or others (mode %o)", path, info.Mode().Perm())
	}
	return nil
}

// flatCert and tlsPayload deliberately retain a custom flat JSON shape because
// Yaegi does not flatten embedded genconf certificate structs.
type flatCert struct {
	CertFile string   `json:"certFile,omitempty"`
	KeyFile  string   `json:"keyFile,omitempty"`
	Stores   []string `json:"stores,omitempty"`
}

type flatTLS struct{}

type flatRouter struct {
	EntryPoints []string `json:"entryPoints,omitempty"`
	Middlewares []string `json:"middlewares,omitempty"`
	Service     string   `json:"service,omitempty"`
	Rule        string   `json:"rule,omitempty"`
	Priority    int      `json:"priority,omitempty"`
	TLS         *flatTLS `json:"tls,omitempty"`
}

type tlsPayload struct {
	certs   []flatCert
	routers map[string]flatRouter
}

func (p *tlsPayload) MarshalJSON() ([]byte, error) {
	result := map[string]interface{}{"tls": map[string]interface{}{"certificates": p.certs}}
	if len(p.routers) != 0 {
		result["http"] = map[string]interface{}{"routers": p.routers}
	}
	return json.Marshal(result)
}

var localhostHostRule = regexp.MustCompile("Host\\(`([a-z0-9.-]+)\\.localhost`\\)")

func (p *Provider) mirroredRouters(containers []ContainerInfo) map[string]flatRouter {
	if p.domainSuffix == "localhost" {
		return nil
	}
	result := make(map[string]flatRouter)
	collided := make(map[string]bool)
	keptRouters, keptServices := keptNames(containers)
	for _, container := range containers {
		if keptOffTailnet(container.Labels) {
			continue
		}
		for key, rule := range container.Labels {
			const prefix = "traefik.http.routers."
			const suffix = ".rule"
			if !strings.HasPrefix(key, prefix) || !strings.HasSuffix(key, suffix) {
				continue
			}
			name := strings.TrimSuffix(strings.TrimPrefix(key, prefix), suffix)
			mirrored := localhostHostRule.ReplaceAllString(rule, "Host(`${1}."+p.domainSuffix+"`)")
			if mirrored == rule {
				continue
			}
			base := prefix + name + "."
			service := container.Labels[base+"service"]
			entryPoints := splitLabel(container.Labels[base+"entrypoints"])
			if service == "" || len(entryPoints) == 0 {
				fmt.Fprintf(os.Stderr, "localghostCA[%s]: router %s cannot be mirrored without explicit service and entrypoints\n", p.name, name)
				continue
			}
			service = qualifyReference(service)
			// Traefik balances one service over every container that names it.
			if keptRouters[name] || keptServices[service] {
				collided[name] = true
				continue
			}
			middlewares := splitLabel(container.Labels[base+"middlewares"])
			for index := range middlewares {
				middlewares[index] = qualifyReference(middlewares[index])
			}
			priority, _ := strconv.Atoi(container.Labels[base+"priority"])
			router := flatRouter{EntryPoints: entryPoints, Middlewares: middlewares, Service: service, Rule: mirrored, Priority: priority}
			if strings.EqualFold(container.Labels[base+"tls"], "true") {
				if p.httpOnly {
					// Nothing terminates TLS for this suffix, so the secure
					// twin of a router has no entrypoint to serve.
					continue
				}
				router.TLS = &flatTLS{}
			}
			// A name defined differently by two containers would otherwise be
			// won by iteration order; identical definitions are replicas.
			if existing, seen := result[name]; seen && !reflect.DeepEqual(existing, router) {
				collided[name] = true
				continue
			}
			result[name] = router
		}
	}
	for name := range collided {
		delete(result, name)
		fmt.Fprintf(os.Stderr, "localghostCA[%s]: router %s is defined by multiple containers with different settings, or shares a name with one kept off the tailnet, and cannot be mirrored\n", p.name, name)
	}
	return result
}

// tailnetLabel keeps a container's routes on this machine when it is "false".
const tailnetLabel = "io.localghost.tailnet"

// keptOffTailnet reads any value but a plain yes as a request for privacy, so
// a misspelt one never shares what it was meant to keep.
func keptOffTailnet(labels map[string]string) bool {
	value, labelled := labels[tailnetLabel]
	if !labelled {
		return false
	}
	value = strings.ToLower(strings.TrimSpace(value))
	return value != "true" && value != "1"
}

// keptNames returns the router names and qualified service names used by
// containers kept off the tailnet.
func keptNames(containers []ContainerInfo) (map[string]bool, map[string]bool) {
	routers := make(map[string]bool)
	services := make(map[string]bool)
	for _, container := range containers {
		if !keptOffTailnet(container.Labels) {
			continue
		}
		for key, value := range container.Labels {
			if rest := strings.TrimPrefix(key, "traefik.http.routers."); rest != key {
				routers[strings.SplitN(rest, ".", 2)[0]] = true
				if strings.HasSuffix(key, ".service") {
					services[qualifyReference(value)] = true
				}
			}
			if rest := strings.TrimPrefix(key, "traefik.http.services."); rest != key {
				services[qualifyReference(strings.SplitN(rest, ".", 2)[0])] = true
			}
		}
	}
	return routers, services
}

func splitLabel(value string) []string {
	if strings.TrimSpace(value) == "" {
		return nil
	}
	parts := strings.Split(value, ",")
	result := make([]string, 0, len(parts))
	for _, part := range parts {
		if trimmed := strings.TrimSpace(part); trimmed != "" {
			result = append(result, trimmed)
		}
	}
	return result
}

func qualifyReference(value string) string {
	if strings.Contains(value, "@") {
		return value
	}
	return value + "@docker"
}

// buildSnapshot creates one complete deterministic provider snapshot. Traefik
// applies a provider message as a complete configuration replacement, so old
// and new versions of the same SAN are not published together (selection
// between duplicate SAN certificates would itself be nondeterministic).
func (p *Provider) buildSnapshot() []flatCert {
	certs := make([]flatCert, 0, 1+len(p.activeCerts))
	if p.baseline != nil {
		certs = append(certs, flatCert{CertFile: string(p.baseline.certPEM), KeyFile: string(p.baseline.keyPEM)})
	}
	keys := make([]string, 0, len(p.activeCerts))
	for key := range p.activeCerts {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	for _, key := range keys {
		cert := p.activeCerts[key]
		certs = append(certs, flatCert{CertFile: string(cert.certPEM), KeyFile: string(cert.keyPEM)})
	}
	return certs
}
