// Package traefik_localghost_client implements a Traefik middleware plugin
// that names requests from this machine as 127.0.0.1 and requests from the
// tailnet by the user behind them.
//
// The hub publishes its ports on loopback only, yet Docker hands Traefik those
// connections from an address of its own: the bridge gateway on a native
// daemon, the VM's gateway under Docker Desktop. Left alone, every
// application would be told that address instead of the loopback the browser
// used. Everything else that reaches Traefik is a container on one of its own
// networks (the tailnet gateway among them) or a tailnet device named by the
// gateway's PROXY header. So an IPv4 source that is the gateway, or is on
// none of Traefik's networks and is not a Tailscale address, is this machine.
//
// A Tailscale address is a device the gateway named. With tailnet hosting
// enabled the gateway also answers who owns that address, and the middleware
// records the answer in the identity headers Tailscale Serve uses. What a
// client sent in those headers is always dropped first.
//
// Such a device is only given the names under the tailnet suffix. It can put
// any name in a request's Host header, so without this it could ask for a
// .localhost route, including one kept off the tailnet, by name.
package traefik_localghost_client

import (
	"bufio"
	"context"
	"encoding/hex"
	"errors"
	"fmt"
	"net"
	"net/http"
	"os"
	"strings"
)

type Config struct {
	// RoutesPath is the kernel's IPv4 routing table inside the Traefik
	// container: its default route names the host, and its directly
	// connected routes name the networks containers arrive from.
	RoutesPath string `json:"routesPath,omitempty"`
	// WhoisURL is the tailnet gateway's identity lookup. Empty, as on a hub
	// without tailnet hosting, leaves every request anonymous.
	WhoisURL string `json:"whoisURL,omitempty"`
}

func CreateConfig() *Config { return &Config{RoutesPath: "/proc/net/route"} }

// tailnet is Tailscale's IPv4 range. Tailnet devices are off every local
// network, but they are anything but this machine.
var tailnet = &net.IPNet{IP: net.IPv4(100, 64, 0, 0).To4(), Mask: net.CIDRMask(10, 32)}

// tailnet6 is Tailscale's IPv6 range, fd7a:115c:a1e0::/48.
var tailnet6 = &net.IPNet{IP: net.ParseIP("fd7a:115c:a1e0::"), Mask: net.CIDRMask(48, 128)}

func isTailnet(ip net.IP) bool {
	return ip != nil && (tailnet.Contains(ip) || tailnet6.Contains(ip))
}

type client struct {
	next       http.Handler
	gateway    net.IP
	networks   []*net.IPNet
	identities *identities
}

func New(_ context.Context, next http.Handler, config *Config, _ string) (http.Handler, error) {
	if config == nil || config.RoutesPath == "" {
		return nil, errors.New("localghost client: routesPath is required")
	}
	c := &client{next: next}
	gateway, networks, err := readRoutes(config.RoutesPath)
	if err != nil {
		// Without its own networks to compare against, every source would
		// look like this machine. Leave addresses untouched instead;
		// applications then see Docker's address, as they would without us.
		fmt.Fprintf(os.Stdout, "localghost client: leaving client addresses alone: %v\n", err)
	} else {
		c.gateway = gateway
		c.networks = networks
	}
	if config.WhoisURL != "" {
		c.identities = newIdentities(config.WhoisURL)
	}
	return c, nil
}

func (c *client) ServeHTTP(rw http.ResponseWriter, req *http.Request) {
	var answer *identity
	host, port, err := net.SplitHostPort(req.RemoteAddr)
	if err == nil {
		ip := net.ParseIP(host)
		thisMachine := c.isThisMachine(ip)
		if !thisMachine && isLocalName(req.Host) && c.isFromTailnet(ip, req.Header.Get("X-Real-Ip")) {
			http.Error(rw, "This name is only served on the hub's own machine.", http.StatusNotFound)
			return
		}
		switch {
		case thisMachine:
			req.RemoteAddr = net.JoinHostPort("127.0.0.1", port)
			// Traefik has already recorded the connection's address here. A
			// value it kept from a trusted sender is that sender's claim;
			// leave it be.
			if req.Header.Get("X-Real-Ip") == host {
				req.Header.Set("X-Real-Ip", "127.0.0.1")
			}
		case c.identities != nil:
			if peer := c.tailnetPeer(ip, req.Header.Get("X-Real-Ip")); peer != nil {
				answer = c.identities.lookup(peer.String())
			}
		}
	}
	setIdentity(req.Header, answer)
	c.next.ServeHTTP(rw, req)
}

// tailnetPeer returns the tailnet device behind a request, if any. On the
// HTTPS passthrough the gateway's PROXY header made the device the
// connection itself. On plain HTTP the gateway is the connection and names
// the device in X-Real-Ip, which Traefik kept because the gateway is a
// trusted sender; any other sender's claim is worth nothing.
func (c *client) tailnetPeer(connection net.IP, realIP string) net.IP {
	if isTailnet(connection) {
		return connection
	}
	if claimed := net.ParseIP(realIP); isTailnet(claimed) && c.identities.isGateway(connection) {
		return claimed
	}
	return nil
}

// isFromTailnet reports whether a request came in over the tailnet. Unlike
// tailnetPeer it takes any sender's word for that, since believing a false
// one only turns a request away. The gateway itself carries nothing but tailnet
// requests, and is all there is to go by where Traefik doesn't trust its address
// and so drops what it says about the device.
func (c *client) isFromTailnet(connection net.IP, realIP string) bool {
	if isTailnet(net.ParseIP(realIP)) && !c.isOnOwnNetwork(net.ParseIP(realIP)) {
		return true
	}
	if isTailnet(connection) && !c.isOnOwnNetwork(connection) {
		return true
	}
	return c.identities != nil && c.identities.mayBeGateway(connection)
}

// isOnOwnNetwork reports whether ip is on one of Traefik's own networks,
// which Docker can be told to number from Tailscale's range.
func (c *client) isOnOwnNetwork(ip net.IP) bool {
	for _, network := range c.networks {
		if network.Contains(ip) {
			return true
		}
	}
	return false
}

// isLocalName reports whether a Host header names something only this
// machine has: a .localhost name, or an address or bare name, for which the
// hub's own pages answer as they would here. It reads the name as Traefik's
// router does, whatever its case and with or without a final dot. A HostRegexp
// rule for a .localhost name matches one anywhere in the host unless it is
// anchored, so the name may not appear there at all.
func isLocalName(host string) bool {
	if name, _, err := net.SplitHostPort(host); err == nil {
		host = name
	}
	host = strings.ToLower(strings.TrimSuffix(strings.TrimSpace(host), "."))
	if net.ParseIP(strings.Trim(host, "[]")) != nil {
		return true
	}
	return !strings.Contains(host, ".") || strings.HasPrefix(host, "localhost.") || strings.Contains(host, ".localhost")
}

func (c *client) isThisMachine(ip net.IP) bool {
	// IPv6 is left alone: this table only lists IPv4 networks, so an IPv6
	// container address would otherwise be mistaken for the host.
	ip = ip.To4()
	if ip == nil || ip.IsLoopback() || c.gateway == nil {
		return false
	}
	if ip.Equal(c.gateway) {
		return true
	}
	if tailnet.Contains(ip) {
		return false
	}
	return !c.isOnOwnNetwork(ip)
}

// readRoutes returns the default gateway and the directly connected networks
// from a /proc/net/route table.
func readRoutes(path string) (net.IP, []*net.IPNet, error) {
	file, err := os.Open(path)
	if err != nil {
		return nil, nil, err
	}
	defer file.Close()
	var gateway net.IP
	var networks []*net.IPNet
	scanner := bufio.NewScanner(file)
	scanner.Scan() // header row
	for scanner.Scan() {
		fields := strings.Fields(scanner.Text())
		if len(fields) < 8 {
			continue
		}
		destination, errDestination := parseHexIPv4(fields[1])
		via, errVia := parseHexIPv4(fields[2])
		mask, errMask := parseHexIPv4(fields[7])
		if errDestination != nil || errVia != nil || errMask != nil {
			continue
		}
		switch {
		case destination.Equal(net.IPv4zero) && !via.Equal(net.IPv4zero):
			gateway = via
		case via.Equal(net.IPv4zero):
			networks = append(networks, &net.IPNet{IP: destination, Mask: net.IPMask(mask)})
		}
	}
	if err := scanner.Err(); err != nil {
		return nil, nil, err
	}
	if gateway == nil || len(networks) == 0 {
		return nil, nil, fmt.Errorf("no default gateway and connected network in %s", path)
	}
	return gateway, networks, nil
}

// parseHexIPv4 decodes a /proc/net/route address, which is little-endian hex.
func parseHexIPv4(field string) (net.IP, error) {
	raw, err := hex.DecodeString(field)
	if err != nil {
		return nil, err
	}
	if len(raw) != 4 {
		return nil, fmt.Errorf("not an IPv4 route field: %q", field)
	}
	return net.IPv4(raw[3], raw[2], raw[1], raw[0]).To4(), nil
}
