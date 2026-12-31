# local<span class="brand-accent">ghost</span> security and trust

This project is designed for a trusted local development machine. It is not a
production security design and should not be exposed to a LAN or the internet.

## Current safeguards

The shipped configuration reduces accidental exposure by:

- publishing HTTP only on `127.0.0.1`;
- leaving Traefik's insecure API mode disabled;
- serving the dashboard through `api@internal` on the loopback-bound `web`
  entrypoint;
- setting `exposedByDefault=false` and requiring `traefik.enable=true`;
- selecting the fixed `localghost` network for backend traffic;
- pinning Traefik to an exact image version; and
- disabling anonymous usage reporting and automatic version checks.

These controls limit network exposure and accidental routing. They do not make
the Docker API or an untrusted container safe.

## Docker socket access

Traefik needs Docker metadata and events for label-based discovery. Localghost mounts
`/var/run/docker.sock` read-only into the Traefik container.

Read-only is a filesystem mount property, not a complete authorization boundary
for the Docker API. The API reveals sensitive information about containers,
images, networks, labels, mounts, and host configuration. A vulnerability in
Traefik or its dependencies could expose that metadata and create a serious
trust problem.

Only run reviewed Traefik versions on machines where every user able to modify
Docker container labels or images is already trusted. A restricted Docker
socket proxy is a possible future hardening layer, but localghost does not promise one.

## Package trust

A CLI package that starts Compose is executable host-level instruction. The
bundled Compose file can request privileged containers, Docker socket access,
arbitrary host bind mounts, and published ports.

Before first use or an upgrade:

1. Read the release notes.
2. Inspect the matching `compose.yaml` and repository history.
3. Confirm the package belongs to the expected project.
4. Use a reviewed package version when stronger immutability is required.

For example:

```sh
uvx localghost@1.0.0
```

An unpinned `uvx localghost` invocation may reuse a cached release. Use
`uvx --refresh localghost` when you intentionally want the newest
published release. Dependency update pull requests should be reviewed and pass
the integration suite before release.

[Tailnet hosting](tailscale.md) also runs a program that is not in the package: the
gateway's image, which this repository's CI builds and publishes on GitHub. The package
has the sources, and `localghost hub up --rebuild` builds the image from those instead.

## Application responsibility

Opting into Traefik makes a container reachable from local browsers through the
hub. Applications remain responsible for trusted hosts, CSRF, CORS, callback
URLs, authentication, cookies, and safe handling of development data.

The hub tells applications that a request from this machine came from
`127.0.0.1`. That names the machine rather than its loopback interface: a host
process that connects to Traefik's container address directly arrives from the
same Docker gateway and is named the same way.

The shared Docker network also permits network connections between attached
containers. Do not attach sensitive or untrusted workloads casually. Keep
databases and internal dependencies only on application-private networks unless
they specifically need the shared network.

## HTTPS trust

HTTPS is an explicit local-development opt-in. `localghost trust install` asks
mkcert to install one public development root into the system and NSS stores;
it prints the root fingerprint and explains the scope before the operating
system asks for authorization. The private root and intermediate signing keys
are never passed to mkcert or written to the host state directory.

The command keeps HTTP available when trust setup cannot complete. `localghost
trust remove` first disables the HTTPS listener, then removes the exact root
selected by its fingerprint. Browser trust anchors are powerful: enable this
only on a machine where you trust the installed package and its local Docker
users.

Removing host trust does not delete the private CA Docker volumes or the public
root copy in Localghost's host state directory. This is intentional so a later
opt-in can reuse the same root, but it means `localghost hub down` and
`localghost trust remove` are not complete data removal. Follow the
[complete-removal procedure](operations.md#stop-and-remove) after removing the
public root from host trust stores.

## Out of scope

Localghost does not include public ACME, non-`.localhost` certificates, authentication
for the dashboard, or a restricted socket proxy. The CLI's scaffolding is
limited to local Compose integration.

The optional host bridge uses a pinned Caddy image and connects to
`host.docker.internal`, reaching the host over the Docker gateway address. An
application bound to `127.0.0.1` or `[::1]` does not accept that, so it cannot
be reached through its public URL on its own.

Rather than requiring such an application to widen what it bound, a foreground
`run` relays to it. The relay listens on the Docker gateway address only, on
the same port the application took on loopback, and forwards each connection to
it. Nothing else on the network can reach that address: the hub can, while the
LAN and any tailnet address cannot. The relay lives only as long as the
foreground run.

A foreground run from a terminal keeps a Unix socket, readable only by you, in
`$XDG_RUNTIME_DIR/localghost` or the state directory. Anything that can connect
can type into the application, as your terminal does.

This is narrower than the alternative, a wildcard bind, which exposes the
application port to the LAN. Where a relay is available, the generated Vite and
Astro commands therefore no longer ask for `--host 0.0.0.0`; they still do
wherever a relay cannot be raised, whether or not a loopback bind would happen
to be reachable there, since localghost cannot tell from the outside. When
choosing a bind yourself, prefer a Docker-specific host interface, and use a
host firewall on untrusted networks.

The relay does not start where the gateway address cannot be determined or is
not an address of this host. Availability is proven by binding the address, not
by taking Docker's word for it, so the wider bind is only dropped where the
relay can actually be raised. With a native Linux daemon the application must
otherwise listen on a Docker-reachable interface as before, and a run that
comes up unreachable ends with an explanation rather than waiting. Where Docker
runs inside a VM or under rootless networking -- on macOS, Windows, Docker
Desktop for Linux and rootless Docker -- the bridge's route to the host is
proxied by a process that reaches loopback, so localghost neither relays nor
refuses a loopback bind there.

Relaying applies to tailnet hosting too. An application bound to loopback
becomes reachable by authorized tailnet devices along with every other
application the hub serves, so bind deliberately when a service is meant to
stay on one machine.

The foreground `run` command executes detected Django, Vite, Astro, Laravel,
CakePHP and PHP runners with the checkout user's normal host permissions. Review application
scripts as you would when running them directly.

Managed host runs store their checkout path in a Docker label so the hub's
route listing can identify their location. Anyone with Docker inspection access
can read that label; do not use a sensitive checkout path.

Broader features require separate designs and threat analysis rather than ad
hoc production adaptation of this local configuration.

## Tailnet hosting

Tailnet hosting intentionally expands exposure from one machine to authorized
tailnet devices. The gateway runs Tailscale's userspace networking stack and
does not publish a LAN or public host port. It does not use Tailscale Funnel or
Serve. Tailnet policy must restrict access to the gateway's device tag when the
whole tailnet should not reach development applications.

A device names the application it wants in the request, whatever DNS says, so the
hub only gives a tailnet device names under the suffix. It refuses `.localhost`
names, bare names and addresses, which would otherwise reach every application
and the hub's local page with its project folders. That makes
[`tailnet = false`](tailscale.md#keep-an-application-off-the-tailnet) hold for an
application's own hostnames. It doesn't cover a custom route you add for another
name or without one, such as a bare `PathPrefix`, and the application's hostname is still visible to tailnet devices in the
Traefik dashboard. It limits who can reach an application by accident; it is no
substitute for the application's own authentication.

The refusal follows the device. A proxy of your own, in a container, that passes
on a tailnet device's `X-Real-Ip` while asking the hub for a `.localhost` name is
refused as the device would be.

The share command exchanges a scoped OAuth credential for a temporary
access token, creates a single-use short-lived device auth key, and updates
split DNS. The access token and auth key are held only in process memory. The
Client ID and secret are saved in the operating system keyring — never in
localghost state files — so unshare can restore DNS and a later share can
enroll again without re-entry, until `unshare --forget-credential` deletes
them. The prior split-DNS map is saved because unshare can restore the suffix's prior value. The API update is a domain-scoped
PATCH, so unrelated DNS mappings are untouched. Treat the saved map as
administrative metadata, even though it contains no secret.

The tailnet suffix has its own CA and signer volumes. Each participating client
explicitly installs that public root with `localghost trust install` while the
hub is shared.
This grants the development hub authority for names under that suffix on the
client, so a suffix naming a public TLD or reserved zone (`dev`, `com`, any
two-letter country code, `internal`, …) never gets a tailnet authority — a
root scoped to a real TLD could impersonate real websites on every client.
Such a suffix routes over plain HTTP inside the tailnet instead, with nothing
to trust. A private suffix should not double as a general organizational DNS
suffix either.

A tailnet root is itself name-constrained to its suffix, not only the online
signer beneath it, so the anchor a colleague installs cannot vouch for any
other name even if the offline root key is stolen. The signer refuses to
operate from an unconstrained root posing as a tailnet authority; only the
`.localhost` authority accepts its legacy unconstrained roots, and that root
is installed only on the machine that hosts it.

Clients find the hub through their own Tailscale client rather than DNS:
`localghost tailscale trust` takes the gateway's tailnet address from the
network map the coordination server provides and asks the gateway there for
its root, so WireGuard vouches for which device served it and tailnet DNS
configuration plays no part. What remains trusted is the tailnet itself:
control of the gateway device, or admin rights to replace it. A client
without the tailscale CLI falls back to DNS and should pin the download with
the `--fingerprint` that share and `localghost tailscale status` print.

Phones install the same tailnet root by hand, from the hub page.
The gateway serves it at `http://localghost.<suffix>/root.crt`; it answers
only fixed paths, never maps a request path onto a directory, and refuses to
serve any root not name-constrained to exactly its suffix, so neither a key
from the signer volume nor the unconstrained `.localhost` root can reach a
phone, even if the gateway were misconfigured. The download is plain HTTP
whose host split DNS chooses, so the user compares its fingerprint with the
one `localghost tailscale status` prints from the hub's own state. A phone that
installs it trusts only names under the suffix.

Trusting a tailnet root replaces any earlier root for the same suffix: the
superseded certificate is removed from this client's trust stores before the
new one is written, because both mkcert and certutil identify an installed
authority by the certificate they are handed. When a store refuses the
removal, localghost reports which one, and the superseded root must be removed
with that client's own trust-store tooling.

So that applications learn which tailnet device connected, Traefik believes
forwarded headers on the `web` entrypoint and PROXY protocol headers on
`websecure` from private addresses while tailnet hosting is enabled. The
gateway discards whatever a tailnet client claims about itself before it
speaks for that client. Everything else with a private address that reaches
those entrypoints is this machine, arriving through Docker's loopback port
publisher, or a container on a Docker network, and either could already reach
the applications directly. A local process that forwards outside traffic into
the hub's loopback ports, such as a `tailscale serve` pointed at them, is
trusted the same way, so it must set those headers itself rather than pass on
its clients' own.

The `Tailscale-User-*` identity headers are set by the hub from the gateway's
own lookup of the connecting tailnet address, never from the request. On the
HTTPS passthrough that address is the connection itself, named by the
gateway's PROXY header. On plain HTTP the gateway is the connection and names
the device in `X-Real-Ip`; the hub believes that only when the connection
resolves to the gateway container, so another container on the `localghost`
network cannot borrow a tailnet user's identity by claiming their address.
The lookup itself listens on the `localghost` Docker network, so any container
on it can map a tailnet address to a login; it is not published to the host or
the tailnet.
