package traefik_localghost_client

import (
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"sync"
	"time"
)

// The headers Tailscale Serve sets on requests it forwards, so an application
// written against Serve reads a tailnet user's identity here unchanged.
const (
	headerLogin      = "Tailscale-User-Login"
	headerName       = "Tailscale-User-Name"
	headerProfilePic = "Tailscale-User-Profile-Pic"
)

// identityTTL bounds how long a removed or renamed device keeps its old
// identity on connections that outlive the change. New connections are
// already refused by Tailscale itself once the device or its access is gone.
const identityTTL = 30 * time.Second

// gatewayRetry is how soon a failed lookup of the gateway's address is repeated.
const gatewayRetry = time.Second

// identity is the gateway's answer for one tailnet address; a nil answer is
// a cached miss.
type identity struct {
	Login      string `json:"login"`
	Name       string `json:"name"`
	ProfilePic string `json:"profilePic"`
}

type cachedIdentity struct {
	answer  *identity
	expires time.Time
}

// identities asks the tailnet gateway who owns an address and remembers the
// answer for a while. The gateway looks it up in the node it shares the
// tunnel with, so the answer is authoritative in a way a header from the
// client never is.
type identities struct {
	whoisURL string
	// gatewayHost is the gateway's name in the whois URL. The Docker network
	// resolves it to the container Traefik receives plain-HTTP tailnet
	// requests from, so it tells the gateway's word from another container's.
	gatewayHost string
	client      *http.Client
	now         func() time.Time
	resolve     func(string) ([]net.IP, error)
	mu          sync.Mutex
	cache       map[string]cachedIdentity
	gateway     []net.IP
	gatewayTil  time.Time
	// gatewayFailed is set while the last lookup got no answer at all.
	gatewayFailed bool
}

func newIdentities(whoisURL string) *identities {
	i := &identities{
		whoisURL: whoisURL,
		client:   &http.Client{Timeout: 2 * time.Second},
		now:      time.Now,
		resolve:  net.LookupIP,
		cache:    map[string]cachedIdentity{},
	}
	if parsed, err := url.Parse(whoisURL); err == nil {
		i.gatewayHost = parsed.Hostname()
	}
	return i
}

// isGateway reports whether ip is known to be the tailnet gateway container.
func (i *identities) isGateway(ip net.IP) bool {
	match, _ := i.checkGateway(ip)
	return match
}

// mayBeGateway is isGateway for a caller that would sooner turn a container
// away than let the gateway through: it is also true when nobody can say.
func (i *identities) mayBeGateway(ip net.IP) bool {
	match, certain := i.checkGateway(ip)
	return match || !certain
}

// checkGateway reports whether ip is the gateway's address, and whether that is
// certain. The name is resolved through Docker's DNS. A match is remembered
// briefly, but an address that doesn't match is always looked up again: the
// gateway may have just been recreated under it, and must not pass for another
// container meanwhile. Only a lookup that failed is not repeated at once.
func (i *identities) checkGateway(ip net.IP) (bool, bool) {
	if ip == nil || i.gatewayHost == "" {
		return false, true
	}
	now := i.now()
	i.mu.Lock()
	addresses := i.gateway
	fresh := now.Before(i.gatewayTil)
	failed := i.gatewayFailed
	i.mu.Unlock()
	if fresh && (failed || contains(addresses, ip)) {
		return contains(addresses, ip), !failed
	}
	found, err := i.resolve(i.gatewayHost)
	var problem *net.DNSError
	if errors.As(err, &problem) && problem.IsNotFound {
		// An answer too: there is no gateway to mistake anything for.
		found, err = nil, nil
	}
	i.mu.Lock()
	defer i.mu.Unlock()
	// One field at a time on purpose. Traefik interprets this file, and its
	// interpreter drops a slice assigned along with something else.
	if err != nil {
		// Keep the address it had, and ask again shortly.
		i.gatewayFailed = true
		i.gatewayTil = now.Add(gatewayRetry)
		return contains(i.gateway, ip), false
	}
	i.gatewayFailed = false
	i.gateway = found
	i.gatewayTil = now.Add(identityTTL)
	return contains(found, ip), true
}

func contains(addresses []net.IP, ip net.IP) bool {
	for _, address := range addresses {
		if address.Equal(ip) {
			return true
		}
	}
	return false
}

// lookup returns the identity behind ip, or nil when the gateway does not
// know it or cannot be asked. Failures are cached like misses so a gateway
// that is down is not asked on every request.
func (i *identities) lookup(ip string) *identity {
	now := i.now()
	i.mu.Lock()
	if entry, ok := i.cache[ip]; ok && now.Before(entry.expires) {
		i.mu.Unlock()
		return entry.answer
	}
	i.mu.Unlock()
	answer, err := i.ask(ip)
	if err != nil {
		fmt.Printf("localghost client: leaving %s anonymous: %v\n", ip, err)
	}
	i.mu.Lock()
	i.cache[ip] = cachedIdentity{answer: answer, expires: now.Add(identityTTL)}
	i.mu.Unlock()
	return answer
}

func (i *identities) ask(ip string) (*identity, error) {
	response, err := i.client.Get(i.whoisURL + "?ip=" + url.QueryEscape(ip))
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	switch response.StatusCode {
	case http.StatusOK:
	case http.StatusNotFound:
		return nil, nil
	default:
		return nil, fmt.Errorf("gateway answered %d", response.StatusCode)
	}
	var answer identity
	if err := json.NewDecoder(response.Body).Decode(&answer); err != nil {
		return nil, fmt.Errorf("gateway answer unreadable: %w", err)
	}
	if answer.Login == "" {
		return nil, nil
	}
	return &answer, nil
}

// setIdentity replaces whatever the request claimed about its user with what
// the gateway knows, or with nothing.
func setIdentity(header http.Header, answer *identity) {
	header.Del(headerLogin)
	header.Del(headerName)
	header.Del(headerProfilePic)
	if answer == nil {
		return
	}
	header.Set(headerLogin, answer.Login)
	header.Set(headerName, answer.Name)
	if answer.ProfilePic != "" {
		header.Set(headerProfilePic, answer.ProfilePic)
	}
}
