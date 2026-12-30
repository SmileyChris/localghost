package traefik_localghost_ca

import (
	"context"
	"encoding/json"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

// fakeDocker answers the two questions that the provider has: which containers
// run, and what changes.
type fakeDocker struct {
	t        *testing.T
	endpoint string

	mu         sync.Mutex
	containers []dockerContainer
	lists      int
	events     chan string
	noEvents   bool
	noList     bool
}

func newFakeDocker(t *testing.T) *fakeDocker {
	t.Helper()
	// Not t.TempDir(), whose name can be too long for a socket.
	dir, err := os.MkdirTemp("", "localghost")
	if err != nil {
		t.Fatal(err)
	}
	socket := filepath.Join(dir, "docker.sock")
	listener, err := net.Listen("unix", socket)
	if err != nil {
		t.Fatal(err)
	}
	d := &fakeDocker{t: t, endpoint: "unix://" + socket, events: make(chan string)}
	mux := http.NewServeMux()
	mux.HandleFunc("/containers/json", d.list)
	mux.HandleFunc("/events", d.stream)
	server := &http.Server{Handler: mux}
	go server.Serve(listener)
	t.Cleanup(func() {
		server.Close()
		os.RemoveAll(dir)
	})
	return d
}

func (d *fakeDocker) list(w http.ResponseWriter, _ *http.Request) {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.lists++
	if d.noList {
		http.Error(w, "no list today", http.StatusInternalServerError)
		return
	}
	json.NewEncoder(w).Encode(d.containers)
}

func (d *fakeDocker) stream(w http.ResponseWriter, r *http.Request) {
	d.mu.Lock()
	events, refuse := d.events, d.noEvents
	d.mu.Unlock()
	if refuse {
		http.Error(w, "no events today", http.StatusForbidden)
		return
	}
	var filters map[string][]string
	if err := json.Unmarshal([]byte(r.URL.Query().Get("filters")), &filters); err != nil {
		d.t.Errorf("events were asked for with filters that aren't JSON: %v", err)
	}
	wanted := make(map[string]bool)
	for _, event := range filters["event"] {
		wanted[event] = true
	}
	w.WriteHeader(http.StatusOK)
	w.(http.Flusher).Flush()
	for {
		select {
		case event, open := <-events:
			if !open {
				return
			}
			if wanted[event] {
				w.Write([]byte(`{"Action":"` + event + `"}` + "\n"))
				w.(http.Flusher).Flush()
			}
		case <-r.Context().Done():
			return
		}
	}
}

// run replaces what runs, without telling anyone.
func (d *fakeDocker) run(projects ...string) {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.containers = nil
	for _, project := range projects {
		d.containers = append(d.containers, dockerContainer{
			ID: project, State: "running",
			Labels: map[string]string{"com.docker.compose.project": project},
			NetworkSettings: &struct {
				Networks map[string]struct{} `json:"Networks"`
			}{Networks: map[string]struct{}{"localghost": {}}},
		})
	}
}

// tell announces a change to whoever follows the events.
func (d *fakeDocker) tell(event string) {
	d.mu.Lock()
	events := d.events
	d.mu.Unlock()
	events <- event
}

// hangUp ends the streams of events that are open, and refuses new ones if told to.
func (d *fakeDocker) hangUp(refuse bool) {
	d.mu.Lock()
	defer d.mu.Unlock()
	close(d.events)
	d.events, d.noEvents = make(chan string), refuse
}

func (d *fakeDocker) refuseList(refuse bool) {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.noList = refuse
}

func (d *fakeDocker) asked() int {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.lists
}

// settled returns how often Docker had been asked once that no longer grows.
func (d *fakeDocker) settled() int {
	d.t.Helper()
	for deadline := time.Now().Add(5 * time.Second); time.Now().Before(deadline); {
		before := d.asked()
		time.Sleep(400 * time.Millisecond)
		if d.asked() == before {
			return before
		}
	}
	d.t.Fatal("Docker is asked again and again")
	return 0
}

// follow starts a provider and returns what it publishes.
func follow(t *testing.T, d *fakeDocker, pollInterval, registry string) chan json.Marshaler {
	t.Helper()
	return followWith(t, d, pollInterval, registry, t.TempDir())
}

// followWith does so with a known place for the certificates.
func followWith(t *testing.T, d *fakeDocker, pollInterval, registry, storage string) chan json.Marshaler {
	t.Helper()
	config := CreateConfig()
	if _, err := BootstrapCA(t.TempDir(), storage); err != nil {
		t.Fatal(err)
	}
	config.StoragePath = storage
	config.DockerEndpoint = d.endpoint
	config.Network = "localghost"
	config.PollInterval = pollInterval
	config.RegistryPath = registry
	p, err := New(context.Background(), config, "test")
	if err != nil {
		t.Fatal(err)
	}
	if err := p.Init(); err != nil {
		t.Fatal(err)
	}
	published := make(chan json.Marshaler, 20)
	if err := p.Provide(published); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { p.Stop() })
	return published
}

// expect waits for the next snapshot and checks how many certificates it has. One
// of them is always the hub's own.
func expect(t *testing.T, published chan json.Marshaler, certificates int) {
	t.Helper()
	select {
	case payload := <-published:
		encoded, err := payload.MarshalJSON()
		if err != nil {
			t.Fatal(err)
		}
		if got := snapshotCertificateCount(t, encoded); got != certificates {
			t.Fatalf("published %d certificates, want %d", got, certificates)
		}
	case <-time.After(5 * time.Second):
		t.Fatalf("nothing was published, want a snapshot with %d certificates", certificates)
	}
}

const never = "1h"

func TestEveryKindOfChangeIsPublishedAsDockerTellsOfIt(t *testing.T) {
	t.Parallel()
	d := newFakeDocker(t)
	published := follow(t, d, never, "")
	expect(t, published, 1)
	d.settled()

	for _, event := range []string{"start", "unpause", "connect"} {
		d.run("demo")
		d.tell(event)
		expect(t, published, 2)
		for _, gone := range []string{"die", "pause", "disconnect"} {
			d.run()
			d.tell(gone)
			expect(t, published, 1)
			d.run("demo")
			d.tell(event)
			expect(t, published, 2)
		}
		d.run()
		d.tell("die")
		expect(t, published, 1)
	}
}

func TestDockerIsAskedNothingWhileNothingChanges(t *testing.T) {
	t.Parallel()
	d := newFakeDocker(t)
	d.run("demo")
	expect(t, follow(t, d, "100ms", t.TempDir()), 2)

	before := d.settled()
	time.Sleep(time.Second)
	if after := d.asked(); after != before {
		t.Fatalf("Docker was asked %d times in a second of ten ticks", after-before)
	}
}

func TestAChangeThatDockersListIsLateToShowIsStillPublished(t *testing.T) {
	t.Parallel()
	d := newFakeDocker(t)
	published := follow(t, d, "1s", "")
	expect(t, published, 1)
	d.settled()

	// Told at any point between two ticks, there is time for the list to follow.
	for _, projects := range [][]string{{"demo"}, {}, {"demo", "shop"}, {}} {
		before := d.settled()
		d.tell("connect")
		for d.asked() == before {
			time.Sleep(time.Millisecond)
		}
		time.Sleep(700 * time.Millisecond)
		d.run(projects...)
		expect(t, published, 1+len(projects))
	}
}

func TestDockerIsPolledWhileItsEventsCannotBeFollowed(t *testing.T) {
	t.Parallel()
	d := newFakeDocker(t)
	published := follow(t, d, "100ms", "")
	expect(t, published, 1)
	d.settled()

	d.hangUp(true)
	for _, projects := range [][]string{{"demo"}, {}, {"demo", "shop"}} {
		time.Sleep(300 * time.Millisecond)
		d.run(projects...)
		expect(t, published, 1+len(projects))
	}

	// Followed again as soon as that is possible, and left in peace from then on.
	d.hangUp(false)
	d.settled()
	d.run()
	d.tell("die")
	expect(t, published, 1)
}

func TestDockerIsAskedAgainForAListThatFailed(t *testing.T) {
	t.Parallel()
	d := newFakeDocker(t)
	published := follow(t, d, "100ms", "")
	expect(t, published, 1)
	d.settled()

	d.refuseList(true)
	d.run("demo")
	d.tell("start")
	time.Sleep(500 * time.Millisecond)
	d.refuseList(false)

	expect(t, published, 2)
	d.settled()
}

func TestACertificateThatCouldNotBeStoredIsTriedAgainSoon(t *testing.T) {
	t.Parallel()
	d := newFakeDocker(t)
	storage := t.TempDir()
	published := followWith(t, d, "100ms", "", storage)
	expect(t, published, 1)
	d.settled()

	// Stands in for a full disk.
	inTheWay := filepath.Join(storage, "projects", "demo")
	if err := os.MkdirAll(filepath.Dir(inTheWay), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(inTheWay, nil, 0600); err != nil {
		t.Fatal(err)
	}
	d.run("demo")
	d.tell("start")
	time.Sleep(500 * time.Millisecond)
	if err := os.Remove(inTheWay); err != nil {
		t.Fatal(err)
	}

	expect(t, published, 2)
	d.settled()
}

func TestWhatChangesWhileDockerRestartsIsPublished(t *testing.T) {
	t.Parallel()
	d := newFakeDocker(t)
	published := follow(t, d, never, "")
	expect(t, published, 1)
	d.settled()

	d.run("demo")
	d.hangUp(false)

	expect(t, published, 2)
}

func TestWhatIsRememberedMeanwhileGetsACertificate(t *testing.T) {
	t.Parallel()
	d := newFakeDocker(t)
	registry := t.TempDir()
	published := follow(t, d, "100ms", registry)
	expect(t, published, 1)
	before := d.settled()

	entry := filepath.Join(registry, "shop.json")
	if err := os.WriteFile(entry, []byte(`{"hostname":"shop.localhost"}`), 0600); err != nil {
		t.Fatal(err)
	}
	expect(t, published, 2)
	if err := os.Remove(entry); err != nil {
		t.Fatal(err)
	}
	expect(t, published, 1)

	if again := d.settled(); again == before {
		t.Fatal("published without asking what runs")
	}
}

func TestCertificatesAreLookedAtEveryMinuteOfTheClockOnTheWall(t *testing.T) {
	now := time.Now().Unix()
	for _, test := range []struct {
		name   string
		looked int64
		want   bool
	}{
		{"just now", now, false},
		{"half a minute ago", now - 30, false},
		{"a minute ago", now - 60, true},
		// They end by that clock, which goes on while the machine sleeps.
		{"before a night's sleep", now - 8*3600, true},
		{"before the clock was put back", now + 3600, true},
	} {
		p := &Provider{following: true, lookedAt: test.looked}
		if got := p.due(); got != test.want {
			t.Errorf("looked %s: due is %v, want %v", test.name, got, test.want)
		}
	}
}

func TestLosingDockersEventsIsSaidOnce(t *testing.T) {
	d := newFakeDocker(t)
	d.hangUp(true)
	said := captureStderr(t, func() {
		published := follow(t, d, "100ms", "")
		expect(t, published, 1)
		time.Sleep(2500 * time.Millisecond)
	})
	if got := strings.Count(said, "can't follow Docker"); got != 1 {
		t.Fatalf("said %d times that Docker can't be followed, want once:\n%s", got, said)
	}
}

func captureStderr(t *testing.T, action func()) string {
	t.Helper()
	file, err := os.CreateTemp(t.TempDir(), "stderr")
	if err != nil {
		t.Fatal(err)
	}
	defer file.Close()
	stderr := os.Stderr
	os.Stderr = file
	defer func() { os.Stderr = stderr }()
	action()
	said, err := os.ReadFile(file.Name())
	if err != nil {
		t.Fatal(err)
	}
	return string(said)
}
