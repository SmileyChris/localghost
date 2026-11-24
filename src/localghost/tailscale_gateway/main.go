package main

import (
	"context"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httputil"
	"net/netip"
	"net/url"
	"os"
	"os/signal"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/miekg/dns"
	"tailscale.com/tsnet"
)

var dnsLabel = regexp.MustCompile(`^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$`)

// The health listener binds container loopback, not the tailnet: it exists
// only for Docker's healthcheck, which runs this same binary with
// --health-probe inside the container.
const healthAddress = "127.0.0.1:41823"

type configuration struct {
	suffix      string
	hostname    string
	stateDir    string
	rootCA      string
	httpTarget  string
	httpsTarget string
	// httpsProxyProtocol names each tailnet client to the HTTPS target in a
	// PROXY protocol header; the hub's websecure entrypoint expects one.
	httpsProxyProtocol bool
	bootstrap          bool
}

// servesHTTPS reports whether the gateway fronts a TLS-terminating Traefik.
// Without a root there is no tailnet authority to trust, so the trust host
// and the 443 proxy stay off and *.suffix answers over plain HTTP inside the
// WireGuard tunnel.
func (cfg configuration) servesHTTPS() bool {
	return cfg.rootCA != ""
}

func main() {
	var cfg configuration
	flag.StringVar(&cfg.suffix, "suffix", "", "private DNS suffix")
	flag.StringVar(&cfg.hostname, "hostname", "", "tailnet node hostname")
	flag.StringVar(&cfg.stateDir, "state-dir", "/var/lib/localghost-tailscale", "tsnet state directory")
	flag.StringVar(&cfg.rootCA, "root-ca", "", "public root certificate; empty serves HTTP only")
	flag.StringVar(&cfg.httpTarget, "http-target", "traefik:80", "HTTP proxy target")
	flag.StringVar(&cfg.httpsTarget, "https-target", "", "HTTPS TCP target; required with --root-ca")
	flag.BoolVar(&cfg.httpsProxyProtocol, "https-proxy-protocol", false, "name each tailnet client to the HTTPS target in a PROXY protocol v1 header")
	flag.BoolVar(&cfg.bootstrap, "bootstrap", false, "enroll from an auth key on stdin, then exit")
	healthProbe := flag.Bool("health-probe", false, "check the running gateway's health listener, then exit")
	flag.Parse()
	if *healthProbe {
		if err := probeHealth("http://" + healthAddress); err != nil {
			log.Fatal(err)
		}
		return
	}
	if err := validateConfiguration(cfg); err != nil {
		log.Fatal(err)
	}
	if cfg.bootstrap {
		if err := bootstrap(cfg); err != nil {
			log.Fatal(err)
		}
		return
	}

	ctx, cancel := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer cancel()
	if err := run(ctx, cfg); err != nil && !errors.Is(err, context.Canceled) {
		log.Fatal(err)
	}
}

func bootstrap(cfg configuration) error {
	value, err := io.ReadAll(io.LimitReader(os.Stdin, 4097))
	if err != nil {
		return fmt.Errorf("reading auth key: %w", err)
	}
	if len(value) > 4096 {
		return errors.New("auth key exceeds 4096 bytes")
	}
	authKey := strings.TrimSpace(string(value))
	if authKey == "" {
		return errors.New("auth key is required on stdin")
	}
	server := &tsnet.Server{
		Hostname: cfg.hostname,
		Dir:      cfg.stateDir,
		AuthKey:  authKey,
		Logf:     log.Printf,
	}
	defer server.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
	defer cancel()
	if _, err := server.Up(ctx); err != nil {
		return fmt.Errorf("enrolling tsnet node: %w", err)
	}
	ip4, ip6 := server.TailscaleIPs()
	if !ip4.IsValid() {
		return errors.New("enrolled node has no Tailscale IPv4 address")
	}
	fmt.Printf("IPv4=%s\nIPv6=%s\n", ip4, ip6)
	return nil
}

func validateConfiguration(cfg configuration) error {
	if !dnsLabel.MatchString(cfg.suffix) {
		return fmt.Errorf("suffix %q must be one lowercase DNS label", cfg.suffix)
	}
	if !dnsLabel.MatchString(cfg.hostname) {
		return fmt.Errorf("hostname %q must be one lowercase DNS label", cfg.hostname)
	}
	if len(cfg.hostname) > 63 {
		return fmt.Errorf("hostname %q exceeds 63 characters", cfg.hostname)
	}
	if _, _, err := net.SplitHostPort(cfg.httpTarget); err != nil {
		return fmt.Errorf("invalid HTTP target: %w", err)
	}
	if cfg.servesHTTPS() {
		if _, _, err := net.SplitHostPort(cfg.httpsTarget); err != nil {
			return fmt.Errorf("invalid HTTPS target: %w", err)
		}
	}
	return nil
}

func run(ctx context.Context, cfg configuration) error {
	server := &tsnet.Server{
		Hostname: cfg.hostname,
		Dir:      cfg.stateDir,
		AuthKey:  os.Getenv("TS_AUTHKEY"),
		Logf:     log.Printf,
	}
	defer server.Close()
	upContext, cancel := context.WithTimeout(ctx, 90*time.Second)
	defer cancel()
	if _, err := server.Up(upContext); err != nil {
		return fmt.Errorf("connecting persisted tsnet node: %w", err)
	}
	ip4, ip6 := server.TailscaleIPs()
	if !ip4.IsValid() {
		return errors.New("tsnet did not receive an IPv4 address")
	}
	log.Printf("tailnet gateway ready hostname=%s IPv4=%s IPv6=%s suffix=%s https=%t", cfg.hostname, ip4, ip6, cfg.suffix, cfg.servesHTTPS())

	errCh := make(chan error, 8)
	startDNS(ctx, server, cfg.suffix, ip4, ip6, errCh)
	startHTTP(ctx, server, cfg, errCh)
	if cfg.servesHTTPS() {
		startTCPProxy(ctx, server, ":443", cfg.httpsTarget, cfg.httpsProxyProtocol, errCh)
	}
	startIdentity(ctx, server, errCh)
	startHealth(ctx, errCh)

	select {
	case <-ctx.Done():
		return ctx.Err()
	case err := <-errCh:
		return err
	}
}

func startDNS(ctx context.Context, server *tsnet.Server, suffix string, ip4, ip6 netip.Addr, errCh chan<- error) {
	handler := dns.HandlerFunc(func(w dns.ResponseWriter, request *dns.Msg) {
		response := dnsResponse(request, suffix, ip4, ip6)
		_ = w.WriteMsg(response)
	})
	// tsnet needs an explicit address per family for UDP, so IPv6-preferring
	// resolvers get their own listener rather than silence.
	var udpConns []net.PacketConn
	for _, address := range dnsListenAddresses(ip4, ip6) {
		udp, err := server.ListenPacket("udp", address)
		if err != nil {
			for _, conn := range udpConns {
				_ = conn.Close()
			}
			errCh <- fmt.Errorf("listening for UDP DNS on %s: %w", address, err)
			return
		}
		udpConns = append(udpConns, udp)
	}
	tcp, err := server.Listen("tcp", ":53")
	if err != nil {
		for _, conn := range udpConns {
			_ = conn.Close()
		}
		errCh <- fmt.Errorf("listening for TCP DNS: %w", err)
		return
	}
	servers := []*dns.Server{{Listener: tcp, Handler: handler}}
	for _, conn := range udpConns {
		servers = append(servers, &dns.Server{PacketConn: conn, Handler: handler})
	}
	for _, dnsServer := range servers {
		dnsServer := dnsServer
		go func() {
			if err := dnsServer.ActivateAndServe(); err != nil && ctx.Err() == nil {
				errCh <- fmt.Errorf("serving DNS: %w", err)
			}
		}()
	}
	go func() {
		<-ctx.Done()
		for _, dnsServer := range servers {
			_ = dnsServer.Shutdown()
		}
	}()
}

func dnsListenAddress(ip netip.Addr) string {
	return net.JoinHostPort(ip.String(), "53")
}

func dnsListenAddresses(ip4, ip6 netip.Addr) []string {
	addresses := []string{dnsListenAddress(ip4)}
	if ip6.IsValid() {
		addresses = append(addresses, dnsListenAddress(ip6))
	}
	return addresses
}

func dnsResponse(request *dns.Msg, suffix string, ip4, ip6 netip.Addr) *dns.Msg {
	response := new(dns.Msg)
	response.SetReply(request)
	response.Authoritative = true
	if len(request.Question) != 1 {
		response.Rcode = dns.RcodeFormatError
		return response
	}
	question := request.Question[0]
	name := strings.TrimSuffix(strings.ToLower(question.Name), ".")
	zone := "." + suffix
	if !strings.HasSuffix(name, zone) || name == suffix || !validTailnetName(strings.TrimSuffix(name, zone)) {
		response.Rcode = dns.RcodeNameError
		return response
	}
	// The gateway address is fixed for the life of the node, so a minute of
	// caching costs nothing and keeps per-connection DNS chatter down.
	const ttl = 60
	switch question.Qtype {
	case dns.TypeA:
		response.Answer = append(response.Answer, &dns.A{
			Hdr: dns.RR_Header{Name: question.Name, Rrtype: dns.TypeA, Class: dns.ClassINET, Ttl: ttl},
			A:   net.IP(ip4.AsSlice()),
		})
	case dns.TypeAAAA:
		if ip6.IsValid() {
			response.Answer = append(response.Answer, &dns.AAAA{
				Hdr:  dns.RR_Header{Name: question.Name, Rrtype: dns.TypeAAAA, Class: dns.ClassINET, Ttl: ttl},
				AAAA: net.IP(ip6.AsSlice()),
			})
		}
	}
	return response
}

func validTailnetName(prefix string) bool {
	prefix = strings.TrimSuffix(prefix, ".")
	if prefix == "" {
		return false
	}
	parts := strings.Split(prefix, ".")
	if len(parts) > 2 {
		return false
	}
	for _, part := range parts {
		if !dnsLabel.MatchString(part) {
			return false
		}
	}
	return true
}

func healthHandler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("ok\n"))
	})
	return mux
}

func probeHealth(baseURL string) error {
	client := &http.Client{Timeout: 2 * time.Second}
	response, err := client.Get(baseURL + "/healthz")
	if err != nil {
		return fmt.Errorf("health listener unreachable: %w", err)
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		return fmt.Errorf("health listener answered %d", response.StatusCode)
	}
	return nil
}

func startHealth(ctx context.Context, errCh chan<- error) {
	// Reached only after tsnet is up, so answering at all means the node is
	// enrolled and the tailnet listeners were started; any listener failure
	// exits the process, which Docker also observes.
	listener, err := net.Listen("tcp", healthAddress)
	if err != nil {
		errCh <- fmt.Errorf("listening for health checks: %w", err)
		return
	}
	healthServer := &http.Server{Handler: healthHandler(), ReadHeaderTimeout: 5 * time.Second}
	go func() {
		if err := healthServer.Serve(listener); err != nil && !errors.Is(err, http.ErrServerClosed) {
			errCh <- fmt.Errorf("serving health checks: %w", err)
		}
	}()
	go func() {
		<-ctx.Done()
		_ = healthServer.Close()
	}()
}

// newHTTPProxy forwards tailnet HTTP to target with the original Host header.
// Traefik believes forwarded headers from the gateway, so whatever a tailnet
// client claimed about itself is dropped and replaced with the address its
// connection actually came from.
//
// peerOS, when set, names the operating system of the tailnet device that
// sent a request (empty when unknown). It travels to Traefik as
// peerOSHeader so the hub page can put a phone's own steps first; a client's
// own copy of that header is always dropped.
func newHTTPProxy(target string, peerOS func(*http.Request) string) *httputil.ReverseProxy {
	upstream := &url.URL{Scheme: "http", Host: target}
	return &httputil.ReverseProxy{
		Rewrite: func(request *httputil.ProxyRequest) {
			request.SetURL(upstream)
			request.Out.Host = request.In.Host
			stripForwardedHeaders(request.Out.Header)
			request.SetXForwarded()
			if client := request.Out.Header.Get("X-Forwarded-For"); client != "" {
				request.Out.Header.Set("X-Real-Ip", client)
			}
			request.Out.Header.Del(peerOSHeader)
			if peerOS != nil {
				if name := peerOS(request.In); name != "" {
					request.Out.Header.Set(peerOSHeader, name)
				}
			}
		},
	}
}

// peerOSHeader carries the requesting tailnet device's operating system, as
// its own Tailscale client reports it ("android", "iOS", "macOS", ...).
const peerOSHeader = "X-Localghost-Peer-Os"

// hubPeerOS asks tailscaled which node sent a request for the hub's own
// page, localghost.<suffix>, and returns the OS that node reports. Requests
// for applications never pay for the lookup.
func hubPeerOS(cfg configuration, whois func(context.Context, string) (string, error)) func(*http.Request) string {
	index := "localghost." + cfg.suffix
	return func(request *http.Request) string {
		if requestHost(request) != index {
			return ""
		}
		ctx, cancel := context.WithTimeout(request.Context(), time.Second)
		defer cancel()
		name, err := whois(ctx, request.RemoteAddr)
		if err != nil {
			return ""
		}
		return name
	}
}

// requestHost is the request's hostname, lower-cased, without port, brackets
// or a trailing dot.
func requestHost(request *http.Request) string {
	host := request.Host
	if parsed, _, err := net.SplitHostPort(host); err == nil {
		host = parsed
	}
	return strings.TrimSuffix(strings.ToLower(strings.Trim(host, "[]")), ".")
}

// stripForwardedHeaders removes every header Traefik would take as a proxy's
// word about the original request: the X-Forwarded-* family, X-Real-Ip, and
// the standard Forwarded header.
func stripForwardedHeaders(header http.Header) {
	for name := range header {
		if strings.HasPrefix(name, "X-Forwarded-") {
			header.Del(name)
		}
	}
	header.Del("X-Real-Ip")
	header.Del("Forwarded")
}

func startHTTP(ctx context.Context, server *tsnet.Server, cfg configuration, errCh chan<- error) {
	listener, err := server.Listen("tcp", ":80")
	if err != nil {
		errCh <- fmt.Errorf("listening for HTTP: %w", err)
		return
	}
	var peerOS func(*http.Request) string
	if client, err := server.LocalClient(); err == nil {
		peerOS = hubPeerOS(cfg, func(ctx context.Context, remoteAddr string) (string, error) {
			who, err := client.WhoIs(ctx, remoteAddr)
			if err != nil {
				return "", err
			}
			if who.Node == nil {
				return "", nil
			}
			return who.Node.Hostinfo.OS(), nil
		})
	}
	proxy := newHTTPProxy(cfg.httpTarget, peerOS)
	handler := http.HandlerFunc(func(w http.ResponseWriter, request *http.Request) {
		if serveTrust(w, request, cfg) {
			return
		}
		proxy.ServeHTTP(w, request)
	})
	httpServer := &http.Server{Handler: handler, ReadHeaderTimeout: 10 * time.Second}
	go func() {
		if err := httpServer.Serve(listener); err != nil && !errors.Is(err, http.ErrServerClosed) {
			errCh <- fmt.Errorf("serving HTTP: %w", err)
		}
	}()
	go func() {
		<-ctx.Done()
		shutdown, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = httpServer.Shutdown(shutdown)
	}()
}

// serveTrust owns the root download on the hub's own hosts: localghost.<suffix>,
// whose index page Traefik renders, the deprecated trust.<suffix>, which still
// serves the root to older CLIs but sends browsers on to the index, and the
// gateway's bare tailnet address. That last is how `tailscale trust` finds a
// hub without DNS: it takes the address from its own network map, so
// WireGuard vouches for who answers, and asks here for the suffix and root.
// Every other request belongs to the reverse proxy.
func serveTrust(w http.ResponseWriter, request *http.Request, cfg configuration) bool {
	if !cfg.servesHTTPS() {
		return false
	}
	host := requestHost(request)
	index := "localghost." + cfg.suffix
	direct := net.ParseIP(host) != nil
	if host != index && host != "trust."+cfg.suffix && !direct {
		return false
	}
	switch {
	case request.URL.Path == "/.well-known/localghost/root.pem":
		serveRoot(w, cfg)
	case request.URL.Path == "/root.crt":
		serveRootDER(w, cfg)
	case request.URL.Path == "/.well-known/localghost/hub.json":
		serveHub(w, cfg)
	case host == index || direct:
		return false
	default:
		http.Redirect(w, request, "http://"+index+"/", http.StatusMovedPermanently)
	}
	return true
}

// serveHub describes this hub to a client that reached it by node: the
// suffix it routes and the root it signs that suffix with.
func serveHub(w http.ResponseWriter, cfg configuration) {
	value, _, err := loadRoot(cfg.rootCA, cfg.suffix)
	if err != nil {
		http.Error(w, "public root is unavailable", http.StatusServiceUnavailable)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	_ = json.NewEncoder(w).Encode(map[string]string{"suffix": cfg.suffix, "root": string(value)})
}

// loadRoot reads the one public root this gateway may hand out. Only a root
// name-constrained to exactly this suffix qualifies: whoever installs it,
// phones included, then trusts it for nothing but *.suffix. An unconstrained
// root, such as the .localhost authority's, is refused even if the gateway
// is pointed at one by mistake.
func loadRoot(path, suffix string) ([]byte, *x509.Certificate, error) {
	value, err := os.ReadFile(filepath.Clean(path))
	if err != nil {
		return nil, nil, err
	}
	block, rest := pem.Decode(value)
	if block == nil || block.Type != "CERTIFICATE" || len(strings.TrimSpace(string(rest))) != 0 {
		return nil, nil, errors.New("public root is not a single certificate PEM")
	}
	certificate, err := x509.ParseCertificate(block.Bytes)
	if err != nil || !certificate.IsCA {
		return nil, nil, errors.New("public root is not a certificate authority")
	}
	if !certificate.PermittedDNSDomainsCritical ||
		len(certificate.PermittedDNSDomains) != 1 ||
		certificate.PermittedDNSDomains[0] != suffix ||
		len(certificate.ExcludedDNSDomains) != 0 {
		return nil, nil, fmt.Errorf("public root is not name-constrained to exactly .%s", suffix)
	}
	return value, certificate, nil
}

func serveRoot(w http.ResponseWriter, cfg configuration) {
	value, _, err := loadRoot(cfg.rootCA, cfg.suffix)
	if err != nil {
		http.Error(w, "public root is unavailable", http.StatusServiceUnavailable)
		return
	}
	w.Header().Set("Content-Type", "application/x-pem-file")
	w.Header().Set("Cache-Control", "no-store")
	_, _ = w.Write(value)
}

// serveRootDER is the root as phones install it: DER typed as a CA
// certificate, which iOS Safari offers as a profile and Android saves for
// Settings → Install a certificate, whose picker wants a .crt name.
func serveRootDER(w http.ResponseWriter, cfg configuration) {
	_, certificate, err := loadRoot(cfg.rootCA, cfg.suffix)
	if err != nil {
		http.Error(w, "public root is unavailable", http.StatusServiceUnavailable)
		return
	}
	w.Header().Set("Content-Type", "application/x-x509-ca-cert")
	w.Header().Set("Content-Disposition", fmt.Sprintf(`attachment; filename="localghost-%s-root.crt"`, cfg.suffix))
	w.Header().Set("Cache-Control", "no-store")
	_, _ = w.Write(certificate.Raw)
}

func startTCPProxy(ctx context.Context, server *tsnet.Server, address, target string, proxyProtocol bool, errCh chan<- error) {
	listener, err := server.Listen("tcp", address)
	if err != nil {
		errCh <- fmt.Errorf("listening on %s: %w", address, err)
		return
	}
	go func() {
		<-ctx.Done()
		_ = listener.Close()
	}()
	go func() {
		for {
			incoming, err := listener.Accept()
			if err != nil {
				if ctx.Err() == nil {
					errCh <- fmt.Errorf("accepting on %s: %w", address, err)
				}
				return
			}
			go proxyConnection(ctx, incoming, target, proxyProtocol)
		}
	}()
}

// proxyConnection relays one tailnet connection to target. With proxyProtocol
// it first names the tailnet peer in a PROXY protocol v1 header: the stream is
// TLS the gateway never opens, so this is the only way Traefik can learn who
// connected rather than seeing the gateway itself.
func proxyConnection(ctx context.Context, incoming net.Conn, target string, proxyProtocol bool) {
	defer incoming.Close()
	dialer := net.Dialer{Timeout: 10 * time.Second}
	outgoing, err := dialer.DialContext(ctx, "tcp", target)
	if err != nil {
		log.Printf("proxy dial %s failed: %v", target, err)
		return
	}
	defer outgoing.Close()
	if proxyProtocol {
		header := proxyProtocolHeader(incoming.RemoteAddr(), incoming.LocalAddr())
		if _, err := io.WriteString(outgoing, header); err != nil {
			log.Printf("proxy header to %s failed: %v", target, err)
			return
		}
	}
	var wait sync.WaitGroup
	wait.Add(2)
	copyHalf := func(destination, source net.Conn) {
		defer wait.Done()
		_, _ = io.Copy(destination, source)
		if closer, ok := destination.(interface{ CloseWrite() error }); ok {
			_ = closer.CloseWrite()
		}
	}
	go copyHalf(outgoing, incoming)
	go copyHalf(incoming, outgoing)
	wait.Wait()
}

// proxyProtocolHeader renders the PROXY protocol v1 line for a connection from
// source to destination. v1 names one address family for both ends, so a pair
// that disagrees, or an address that is not ip:port, is sent as UNKNOWN and
// the receiver keeps the connection's own addresses.
func proxyProtocolHeader(source, destination net.Addr) string {
	from, errFrom := netip.ParseAddrPort(source.String())
	to, errTo := netip.ParseAddrPort(destination.String())
	if errFrom != nil || errTo != nil {
		return "PROXY UNKNOWN\r\n"
	}
	fromIP := from.Addr().Unmap().WithZone("")
	toIP := to.Addr().Unmap().WithZone("")
	if fromIP.Is4() != toIP.Is4() {
		return "PROXY UNKNOWN\r\n"
	}
	family := "TCP4"
	if fromIP.Is6() {
		family = "TCP6"
	}
	return fmt.Sprintf("PROXY %s %s %s %d %d\r\n", family, fromIP, toIP, from.Port(), to.Port())
}
