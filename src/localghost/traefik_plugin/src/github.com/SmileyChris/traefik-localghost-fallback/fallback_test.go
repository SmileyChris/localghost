package traefik_localghost_fallback

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/pem"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func writeEntry(t *testing.T, dir, name, hostname string) {
	t.Helper()
	writeEntryDir(t, dir, name, hostname, "/home/dev/"+name)
}

func writeEntryDir(t *testing.T, dir, name, hostname, directory string) {
	t.Helper()
	payload := `{
  "hostname": "` + hostname + `",
  "name": "` + name + `",
  "directory": "` + directory + `",
  "type": "django",
  "last_started": "` + time.Now().Add(-26*time.Hour).Format(time.RFC3339) + `"
}`
	if err := os.WriteFile(filepath.Join(dir, name+".json"), []byte(payload), 0o644); err != nil {
		t.Fatal(err)
	}
}

func handler(t *testing.T, registry string) http.Handler {
	t.Helper()
	return handlerWithRouters(t, registry, "")
}

// handlerWithRouters points the online check at routersURL; empty turns it
// off, so tests never reach a real hub on this machine.
func handlerWithRouters(t *testing.T, registry, routersURL string) http.Handler {
	t.Helper()
	next := http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
		t.Fatal("fallback must not call the next handler")
	})
	config := CreateConfig()
	config.RegistryPath = registry
	config.RoutersURL = routersURL
	h, err := New(context.Background(), next, config, "localghost-fallback")
	if err != nil {
		t.Fatal(err)
	}
	return h
}

func get(h http.Handler, host, accept string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodGet, "http://"+host+"/", nil)
	req.Host = host
	if accept != "" {
		req.Header.Set("Accept", accept)
	}
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	return rec
}

func TestKnownHostServes503GhostPage(t *testing.T) {
	dir := t.TempDir()
	writeEntry(t, dir, "blog", "blog.localhost")
	rec := get(handler(t, dir), "blog.localhost", "text/html")
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("status = %d, want 503", rec.Code)
	}
	body := rec.Body.String()
	for _, want := range []string{"blog", "/home/dev/blog", "uvx localghost restart blog", "uvx localghost sessions forget blog", "data:image/png;base64,"} {
		if !strings.Contains(body, want) {
			t.Fatalf("body missing %q:\n%s", want, body)
		}
	}
	if strings.Contains(body, "\U0001F47B") {
		t.Fatal("ghost page must use the logo image, not the ghost emoji")
	}
}

func TestHostPortIsStripped(t *testing.T) {
	dir := t.TempDir()
	writeEntry(t, dir, "blog", "blog.localhost")
	rec := get(handler(t, dir), "blog.localhost:8080", "text/html")
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("status = %d, want 503", rec.Code)
	}
}

func TestUnknownHostServes404WithProjectList(t *testing.T) {
	dir := t.TempDir()
	writeEntry(t, dir, "blog", "blog.localhost")
	rec := get(handler(t, dir), "mystery.localhost", "text/html")
	if rec.Code != http.StatusNotFound {
		t.Fatalf("status = %d, want 404", rec.Code)
	}
	if !strings.Contains(rec.Body.String(), "blog.localhost") {
		t.Fatalf("404 page should list known projects:\n%s", rec.Body.String())
	}
}

func TestUnknownHostProjectLinksCarryHubPort(t *testing.T) {
	dir := t.TempDir()
	writeEntry(t, dir, "blog", "blog.localhost")
	rec := get(handler(t, dir), "mystery.localhost:18080", "text/html")
	if rec.Code != http.StatusNotFound {
		t.Fatalf("status = %d, want 404", rec.Code)
	}
	if !strings.Contains(rec.Body.String(), `href="//blog.localhost:18080"`) {
		t.Fatalf("404 page project link should carry the hub's port:\n%s", rec.Body.String())
	}
}

func TestUnknownHostProjectLinksOmitDefaultPort(t *testing.T) {
	dir := t.TempDir()
	writeEntry(t, dir, "blog", "blog.localhost")
	rec := get(handler(t, dir), "mystery.localhost", "text/html")
	if !strings.Contains(rec.Body.String(), `href="//blog.localhost"`) {
		t.Fatalf("404 page project link should not append a port when the request had none:\n%s", rec.Body.String())
	}
}

func TestMissingRegistryDirDegradesToGeneric404(t *testing.T) {
	rec := get(handler(t, filepath.Join(t.TempDir(), "absent")), "x.localhost", "text/html")
	if rec.Code != http.StatusNotFound {
		t.Fatalf("status = %d, want 404", rec.Code)
	}
}

func TestMalformedEntryIsSkipped(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "bad.json"), []byte("{nope"), 0o644); err != nil {
		t.Fatal(err)
	}
	writeEntry(t, dir, "blog", "blog.localhost")
	rec := get(handler(t, dir), "blog.localhost", "text/html")
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("status = %d, want 503", rec.Code)
	}
}

func TestPlainTextGhostSuggestsRestart(t *testing.T) {
	dir := t.TempDir()
	writeEntry(t, dir, "blog", "blog.localhost")
	rec := get(handler(t, dir), "blog.localhost", "application/json")
	if !strings.Contains(rec.Body.String(), "uvx localghost restart blog") {
		t.Fatalf("plain-text ghost should suggest restart: %q", rec.Body.String())
	}
}

func TestNonHTMLAcceptGetsPlainText(t *testing.T) {
	dir := t.TempDir()
	writeEntry(t, dir, "blog", "blog.localhost")
	rec := get(handler(t, dir), "blog.localhost", "application/json")
	if got := rec.Header().Get("Content-Type"); !strings.HasPrefix(got, "text/plain") {
		t.Fatalf("Content-Type = %q, want text/plain", got)
	}
	if strings.Contains(rec.Body.String(), "<html") {
		t.Fatal("plain-text response must not contain HTML")
	}
}

func TestMissingRegistryPathConfigIsAnError(t *testing.T) {
	next := http.HandlerFunc(func(http.ResponseWriter, *http.Request) {})
	if _, err := New(context.Background(), next, CreateConfig(), "x"); err == nil {
		t.Fatal("expected configuration error")
	}
}

func TestLocalhostServesWelcomePage(t *testing.T) {
	dir := t.TempDir()
	writeEntry(t, dir, "blog", "blog.localhost")
	rec := get(handler(t, dir), "localhost", "text/html")
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	body := rec.Body.String()
	for _, want := range []string{"localghost", "blog.localhost", "data:image/png;base64,", "traefik.localhost"} {
		if !strings.Contains(body, want) {
			t.Fatalf("welcome body missing %q", want)
		}
	}
}

func TestLoopbackIPWelcomeCarriesPortInLinks(t *testing.T) {
	dir := t.TempDir()
	writeEntry(t, dir, "blog", "blog.localhost")
	rec := get(handler(t, dir), "127.0.0.1:18080", "text/html")
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if !strings.Contains(rec.Body.String(), "//blog.localhost:18080") {
		t.Fatalf("welcome links should carry the hub port:\n%s", rec.Body.String())
	}
}

func TestLocalhostPlainTextWelcome(t *testing.T) {
	dir := t.TempDir()
	rec := get(handler(t, dir), "localhost", "application/json")
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if got := rec.Header().Get("Content-Type"); !strings.HasPrefix(got, "text/plain") {
		t.Fatalf("Content-Type = %q, want text/plain", got)
	}
	if !strings.Contains(rec.Body.String(), "hub is running") {
		t.Fatalf("plain welcome missing status line: %q", rec.Body.String())
	}
}

func TestWelcomeWithoutRegistryStillRenders(t *testing.T) {
	rec := get(handler(t, filepath.Join(t.TempDir(), "absent")), "localhost", "text/html")
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
}

func TestWelcomeShowsOnlineStateAndMode(t *testing.T) {
	dir := t.TempDir()
	writeEntry(t, dir, "blog", "blog.localhost")
	writeEntry(t, dir, "shop", "shop.localhost")
	detached := `{"hostname": "api.localhost", "name": "api", "directory": "/home/dev/api",
  "type": "compose", "last_started": "2026-01-01T00:00:00Z", "detached": true,
  "isolated": true}`
	if err := os.WriteFile(filepath.Join(dir, "api.json"), []byte(detached), 0o644); err != nil {
		t.Fatal(err)
	}
	var askedHost string
	api := httptest.NewServer(http.HandlerFunc(func(rw http.ResponseWriter, req *http.Request) {
		askedHost = req.Host
		_, _ = rw.Write([]byte(`[
  {"name": "blog@docker", "rule": "Host(` + "`blog.localhost`" + `)", "status": "enabled"},
  {"name": "api@docker", "rule": "Host(` + "`api.localhost`" + `) || Host(` + "`api.tail`" + `)", "status": "enabled"},
  {"name": "shop@docker", "rule": "Host(` + "`shop.localhost`" + `)", "status": "disabled"}
]`))
	}))
	defer api.Close()

	body := get(handlerWithRouters(t, dir, api.URL), "localhost", "text/html").Body.String()

	if askedHost != "traefik.localhost" {
		t.Fatalf("router API asked with Host %q, want traefik.localhost", askedHost)
	}
	for _, want := range []string{
		`<summary class="running">Running</summary>`,
		`<summary class="running">Running detached, isolated</summary>`,
		// A compose stack stops through Compose, however it was started;
		// anything else through its localghost session.
		`data-cmd="docker compose -p api stop"`,
		`data-cmd="uvx localghost sessions stop blog"`,
		`<span class="project-when">Last started 26 hours ago</span>`,
	} {
		if !strings.Contains(body, want) {
			t.Fatalf("welcome body missing %q:\n%s", want, body)
		}
	}
	if strings.Count(body, `<summary class="running">`) != 2 || strings.Contains(body, "stop shop") {
		t.Fatalf("only blog and api are online:\n%s", body)
	}
}

func TestWelcomeShowsStartTimesWhenTheRouterAPIFails(t *testing.T) {
	dir := t.TempDir()
	writeEntry(t, dir, "blog", "blog.localhost")
	api := httptest.NewServer(http.HandlerFunc(func(rw http.ResponseWriter, _ *http.Request) {
		rw.WriteHeader(http.StatusNotFound)
	}))
	defer api.Close()

	body := get(handlerWithRouters(t, dir, api.URL), "localhost", "text/html").Body.String()

	if strings.Contains(body, "Running ") {
		t.Fatalf("unknown state must not claim running:\n%s", body)
	}
	if !strings.Contains(body, `<span class="project-when">Last started 26 hours ago</span>`) {
		t.Fatalf("welcome body missing start time:\n%s", body)
	}
}

func TestProjectsListRunningByNameThenMostRecentlyStarted(t *testing.T) {
	entries := []entry{
		{Name: "alpha", Hostname: "alpha.localhost", LastStarted: "2026-01-03T00:00:00Z"},
		{Name: "beta", Hostname: "beta.localhost", LastStarted: "2026-01-01T00:00:00Z"},
		{Name: "gamma", Hostname: "gamma.localhost", LastStarted: "2026-01-05T00:00:00Z"},
		{Name: "omega", Hostname: "omega.localhost", LastStarted: "2026-01-02T00:00:00Z"},
	}
	online := map[string]bool{"omega.localhost": true, "beta.localhost": true}
	var names []string
	for _, e := range pageEntries(entries, online, view{Suffix: "localhost"}) {
		names = append(names, e.Name)
	}
	if got := strings.Join(names, " "); got != "beta omega gamma alpha" {
		t.Fatalf("order = %q", got)
	}
}

// routersServing stands in for Traefik's router API with the given hosts
// enabled.
func routersServing(t *testing.T, hosts ...string) string {
	t.Helper()
	var routers []string
	for _, host := range hosts {
		routers = append(routers, `{"rule": "Host(`+"`"+host+"`"+`)", "status": "enabled"}`)
	}
	api := httptest.NewServer(http.HandlerFunc(func(rw http.ResponseWriter, _ *http.Request) {
		_, _ = rw.Write([]byte("[" + strings.Join(routers, ",") + "]"))
	}))
	t.Cleanup(api.Close)
	return api.URL
}

func TestTailnetIndexLinksUnderItsSuffixAndPinsTheRoot(t *testing.T) {
	dir := t.TempDir()
	writeEntry(t, dir, "blog", "blog.localhost")
	writeEntry(t, dir, "shop", "shop.localhost")
	writeEntry(t, dir, "diary", "diary.localhost")
	der := []byte("not really DER, but the digest only needs bytes")
	root := filepath.Join(t.TempDir(), "rootCA.pem")
	if err := os.WriteFile(root, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der}), 0o600); err != nil {
		t.Fatal(err)
	}
	config := CreateConfig()
	config.RegistryPath = dir
	config.RoutersURL = routersServing(t, "blog.localhost", "blog.tail1234", "diary.localhost")
	config.TailnetSuffix = "tail1234"
	config.TailnetRoot = root
	h, err := New(context.Background(), nil, config, "localghost-fallback")
	if err != nil {
		t.Fatal(err)
	}
	digest := sha256.Sum256(der)
	fingerprint := "SHA256:" + strings.ToUpper(hex.EncodeToString(digest[:]))
	command := "uvx localghost tailscale trust tail1234"

	rec := get(h, "localghost.tail1234", "text/html")
	body := rec.Body.String()
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	pairs := []string{}
	for i := 0; i < len(fingerprint[7:]); i += 2 {
		pairs = append(pairs, fingerprint[7+i:9+i])
	}
	for _, want := range []string{
		command, fingerprint, "//blog.tail1234", "//traefik.tail1234",
		"http://localghost.tail1234/.well-known/localghost/root.pem",
		`id="phone"`, `href="http://localghost.tail1234/root.crt" download="localghost-tail1234-root.crt"`,
		strings.Join(pairs, ":"), "Install a certificate", "Certificate Trust Settings",
		"localghost-tail1234-root.crt",
	} {
		if !strings.Contains(body, want) {
			t.Fatalf("tailnet index missing %q:\n%s", want, body)
		}
	}
	// shop is remembered but not running, and diary runs without a tailnet
	// route: both are this machine's business only.
	for _, unwanted := range []string{"blog.localhost", "/home/dev/blog", "shop", "diary"} {
		if strings.Contains(body, unwanted) {
			t.Fatalf("tailnet index leaks %q", unwanted)
		}
	}

	// Another suffix is not this root's to vouch for, and this machine's own
	// page has no tailnet root to offer.
	for _, host := range []string{"localghost.other", "localhost"} {
		body := get(h, host, "text/html").Body.String()
		if strings.Contains(body, "tailscale trust") || strings.Contains(body, "root.crt") || strings.Contains(body, `id="phone"`) {
			t.Fatalf("trust shown on %s", host)
		}
	}

	plain := get(h, "localghost.tail1234", "*/*").Body.String()
	if !strings.Contains(plain, "HTTPS root: http://localghost.tail1234/root.crt ("+fingerprint+")") {
		t.Fatalf("plain-text index missing the root line:\n%s", plain)
	}
	if plain := get(h, "localhost", "*/*").Body.String(); strings.Contains(plain, "HTTPS root") {
		t.Fatalf("local plain-text index offers a tailnet root:\n%s", plain)
	}
}

func TestTailnetReaderGetsNoGhostPageForAStoppedProject(t *testing.T) {
	dir := t.TempDir()
	writeEntry(t, dir, "blog", "blog.localhost")
	writeEntry(t, dir, "shop", "shop.localhost")
	h := handlerWithRouters(t, dir, routersServing(t, "blog.localhost", "blog.tail1234"))

	rec := get(h, "shop.tail1234", "text/html")
	if rec.Code != http.StatusNotFound {
		t.Fatalf("status = %d, want 404", rec.Code)
	}
	body := rec.Body.String()
	if strings.Contains(body, "shop is offline") || strings.Contains(body, "/home/dev") {
		t.Fatalf("tailnet reader learns about a stopped project:\n%s", body)
	}
	if !strings.Contains(body, "//blog.tail1234") || !strings.Contains(body, `href="//localghost.tail1234"`) {
		t.Fatalf("not-found page should link running projects and the index:\n%s", body)
	}
}

func writeForward(t *testing.T, dir, name, state string) {
	t.Helper()
	payload := `{
  "hostname": "` + name + `.localhost",
  "name": "` + name + `",
  "directory": null,
  "type": "forward",
  "last_started": "` + time.Now().Add(-26*time.Hour).Format(time.RFC3339) + `",
  "detached": false,
  "isolated": false,
  "flags": {"type": null, "root": null, "port": 5173, "config": null, "isolate": false, "command": []},
  "forward_state": ` + state + `
}`
	if err := os.WriteFile(filepath.Join(dir, name+".json"), []byte(payload), 0o644); err != nil {
		t.Fatal(err)
	}
}

func TestForwardWaitingPage(t *testing.T) {
	dir := t.TempDir()
	writeForward(t, dir, "api", `"waiting"`)
	body := get(handler(t, dir), "api.localhost", "text/html").Body.String()
	for _, want := range []string{"api", "is waiting", "Forwarding to port 5173; nothing is serving it.", "uvx localghost sessions forget api"} {
		if !strings.Contains(body, want) {
			t.Fatalf("body missing %q:\n%s", want, body)
		}
	}
	for _, unwanted := range []string{"restart api", "is offline"} {
		if strings.Contains(body, unwanted) {
			t.Fatalf("body has %q:\n%s", unwanted, body)
		}
	}
}

func TestForwardStoppedPage(t *testing.T) {
	dir := t.TempDir()
	writeForward(t, dir, "api", `"stopped"`)
	body := get(handler(t, dir), "api.localhost", "text/html").Body.String()
	for _, want := range []string{"is offline", "A forward to port 5173, last started 26 hours ago", "uvx localghost restart api", "uvx localghost sessions forget api"} {
		if !strings.Contains(body, want) {
			t.Fatalf("body missing %q:\n%s", want, body)
		}
	}
	if strings.Contains(body, "is waiting") {
		t.Fatalf("stopped forward reads as waiting:\n%s", body)
	}
}

func TestForwardNullDirectory(t *testing.T) {
	dir := t.TempDir()
	writeForward(t, dir, "api", `null`)
	h := handler(t, dir)
	rec := get(h, "api.localhost", "text/html")
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("status = %d, want 503", rec.Code)
	}
	body := rec.Body.String()
	if strings.Contains(body, "<code></code>") {
		t.Fatalf("empty code element:\n%s", body)
	}
	if !strings.Contains(body, "A forward to port 5173") {
		t.Fatalf("null state should read as stopped:\n%s", body)
	}
	list := get(h, "other.localhost", "text/html").Body.String()
	if !strings.Contains(list, "→ port 5173") {
		t.Fatalf("list row missing port:\n%s", list)
	}
}

func TestProjectEntryUnchanged(t *testing.T) {
	dir := t.TempDir()
	writeEntry(t, dir, "blog", "blog.localhost")
	h := handler(t, dir)
	body := get(h, "blog.localhost", "text/html").Body.String()
	for _, want := range []string{"is offline", "A django project last started 26 hours ago from", "<code>/home/dev/blog</code>", "uvx localghost restart blog"} {
		if !strings.Contains(body, want) {
			t.Fatalf("body missing %q:\n%s", want, body)
		}
	}
	if strings.Contains(body, "is waiting") || strings.Contains(body, "A forward") {
		t.Fatalf("project reads as a forward:\n%s", body)
	}
	if list := get(h, "other.localhost", "text/html").Body.String(); strings.Contains(list, "→ port") {
		t.Fatalf("project row has a port:\n%s", list)
	}
}

func TestDeviceForPrefersTheGatewaysWordOverTheUserAgent(t *testing.T) {
	const (
		android = "Mozilla/5.0 (Linux; Android 14; RMX5101) AppleWebKit/537.36 Chrome/131.0 Mobile Safari/537.36"
		iphone  = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148"
		mac     = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Safari/605.1.15"
	)
	cases := []struct{ peerOS, agent, want string }{
		{"", android, "android"},
		{"", iphone, "ios"},
		{"", mac, ""},
		{"", "", ""},
		{"android", mac, "android"},
		// An iPad's Safari claims to be a Mac; its Tailscale client does not.
		{"iOS", mac, "ios"},
		{"macOS", iphone, ""},
		{"linux", android, ""},
	}
	for _, tc := range cases {
		req := httptest.NewRequest("GET", "http://localghost.tail1234/", nil)
		req.Header.Set("User-Agent", tc.agent)
		if tc.peerOS != "" {
			req.Header.Set(peerOSHeader, tc.peerOS)
		}
		if got := deviceFor(req); got != tc.want {
			t.Fatalf("deviceFor(%q, %q) = %q, want %q", tc.peerOS, tc.agent, got, tc.want)
		}
	}
}

func TestTailnetIndexPutsAPhonesOwnStepsFirst(t *testing.T) {
	root := filepath.Join(t.TempDir(), "rootCA.pem")
	if err := os.WriteFile(root, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: []byte("der")}), 0o600); err != nil {
		t.Fatal(err)
	}
	config := CreateConfig()
	config.RegistryPath = t.TempDir()
	config.RoutersURL = routersServing(t)
	config.TailnetSuffix = "tail1234"
	config.TailnetRoot = root
	h, err := New(context.Background(), nil, config, "localghost-fallback")
	if err != nil {
		t.Fatal(err)
	}
	page := func(host, peerOS string) (string, http.Header) {
		req := httptest.NewRequest("GET", "http://"+host+"/", nil)
		req.Header.Set("Accept", "text/html")
		if peerOS != "" {
			req.Header.Set(peerOSHeader, peerOS)
		}
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		return rec.Body.String(), rec.Header()
	}
	before := func(body, first, second string) bool {
		i, j := strings.Index(body, first), strings.Index(body, second)
		return i >= 0 && j >= 0 && i < j
	}

	desktop, header := page("localghost.tail1234", "")
	if !before(desktop, "tailscale trust tail1234", `id="phone"`) {
		t.Fatal("a computer should see the trust command before the phone section")
	}
	if strings.Contains(desktop, " open>") || strings.Contains(desktop, "Trust this hub on a computer") {
		t.Fatal("a computer's page should fold the whole phone section")
	}
	if !strings.Contains(desktop, `<details class="section" id="phone">`) {
		t.Fatal("a computer's page should keep the phone section, folded")
	}
	if !strings.Contains(header.Get("Vary"), "User-Agent") || !strings.Contains(header.Get("Vary"), peerOSHeader) {
		t.Fatalf("Vary = %q, want the device headers", header.Get("Vary"))
	}

	for _, tc := range []struct{ peerOS, open, shut string }{
		{"android", "<summary>Android</summary>", "<summary>iPhone and iPad</summary>"},
		{"iOS", "<summary>iPhone and iPad</summary>", "<summary>Android</summary>"},
	} {
		body, _ := page("localghost.tail1234", tc.peerOS)
		if !before(body, `id="phone"`, "tailscale trust tail1234") {
			t.Fatalf("%s: the phone section should come before the trust command", tc.peerOS)
		}
		if !strings.Contains(body, "<details open>\n    "+tc.open) {
			t.Fatalf("%s: its own steps should be open:\n%s", tc.peerOS, body)
		}
		if strings.Contains(body, "<details open>\n    "+tc.shut) {
			t.Fatalf("%s: the other phone's steps should stay folded", tc.peerOS)
		}
		if !strings.Contains(body, `<details class="section" id="phone" open>`) {
			t.Fatalf("%s: the phone section should be open", tc.peerOS)
		}
		if !before(body, "Trust this hub on a computer", "tailscale trust tail1234") {
			t.Fatalf("%s: the trust command should fold under a computer heading", tc.peerOS)
		}
	}

	// Without a root to offer, the device changes nothing.
	if body, header := page("localhost", "android"); strings.Contains(body, `id="phone"`) || header.Get("Vary") != "" {
		t.Fatal("this machine's own page has no phone section to reorder")
	}
}
