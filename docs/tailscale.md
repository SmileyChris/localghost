# Tailnet hosting

Localghost can expose every opted-in local route to devices in one Tailscale
tailnet. If the local route is `https://shop.localhost`, enabling the suffix
`tail1234` adds `https://shop.tail1234`; `api.shop.localhost` becomes
`api.shop.tail1234`, and the dashboard becomes `traefik.tail1234`. The hub's
own page is `http://localghost.tail1234`: it lists the hub's projects under the
suffix and, for a private suffix, how to trust its HTTPS. There is no route at
the bare `tail1234` name.

This is an opt-in extension of the local hub. The normal `.localhost` routes
remain loopback-only and keep working when tailnet hosting is disabled.

## How the pieces fit

Four pieces cooperate, and each has exactly one job:

- **The hub** is the `localghost` Docker Compose project: Traefik plus its
  certificate providers. Docker labels on your containers are the single
  routing source of truth: a tailnet route is always a copy of a localhost
  one, so the two cannot drift apart. The only label about the tailnet is the
  one that [keeps an application off it](#keep-an-application-off-the-tailnet).
- **The gateway** is one extra container in that same hub. It appears three
  ways that all name the same thing: Compose service `tailscale-gateway`,
  tailnet device `localghost-<machine>`, named after the hosting machine's
  own tailnet name (what the admin console shows), and "the gateway" in this
  documentation. It joins the tailnet as a userspace node and only
  transports: it answers DNS for the suffix with its own
  tailnet addresses, forwards HTTP to Traefik with the original Host header
  and the requesting device's tailnet address, and passes HTTPS through as
  raw TCP behind a PROXY protocol header naming that device. It also tells the
  hub which tailnet user owns an address, so applications receive
  [Tailscale identity headers](integrating-applications.md#tailnet-identity).
  It terminates no TLS, holds no offline CA material, and has no Docker
  socket.
- **Two certificate authorities** live in Docker volumes, one for
  `.localhost` and one per tailnet suffix, each split into an offline root
  and a constrained online signer. Traefik's provider plugin — one instance
  per suffix — watches the same Docker labels and issues leaf certificates
  from the matching signer. Because the authorities are separate, trusting a
  tailnet root never widens what the `.localhost` root may sign, and vice
  versa.
- **Split DNS** is the only piece outside your machine: a per-suffix entry in
  the tailnet's DNS configuration that sends `*.<suffix>` lookups to the
  gateway. Share adds it, unshare restores exactly what was there before.

A request from another device therefore flows: tailnet DNS → gateway →
Traefik (certificate chosen by SNI from the suffix authority) → the same
container or host bridge that serves the `.localhost` route.

```mermaid
flowchart TB
    D["Tailnet device"] -->|"1. DNS for *.suffix<br/>(split DNS)"| G["Gateway<br/>(tailscale-gateway)"]
    G -.->|"answers with its<br/>own tailnet address"| D
    D -->|"2. HTTP or HTTPS"| G
    G -->|"original Host header<br/>or PROXY protocol"| T["Traefik<br/>(cert chosen by SNI)"]
    T --> A["The same container or<br/>host bridge as .localhost"]
```

## Share it

```sh
localghost tailscale share
```

Without a stored credential, share walks through the one-time admin-console
setup before prompting: allow the device tag (default `tag:localghost`) in the
tailnet [policy file](https://console.tailscale.com/admin/acls/file), for
example

```json
"tagOwners": {"tag:localghost": ["autogroup:admin"]}
```

(skipped when a device in the network map already carries the tag) and create a scoped
[OAuth credential](https://tailscale.com/docs/features/oauth-clients) on the
[Trust credentials](https://console.tailscale.com/admin/settings/trust-credentials)
page with the scopes **DNS: Write** and **Auth Keys: Write** (with that tag
selected). Paste the
Client ID and Client secret at the prompts, or provide them with
`TAILSCALE_CLIENT_ID`/`TAILSCALE_CLIENT_SECRET` or
`--client-id`/`--client-secret`. When a step was missed, the API errors are
translated into the exact console fix instead of raw HTTP responses.

After a successful share, the credential is saved in the system keyring
(service `localghost-tailscale`), so `unshare` and a later share need no
re-entry. It stays there until `localghost tailscale unshare
--forget-credential` removes it, which also works once the hub is unshared.
That only forgets this machine's copy: revoke the OAuth credential in the admin
console's Trust credentials page once no other machine uses it.
Without a usable keyring, localghost warns and stores nothing, and `unshare`
prompts for a client with the DNS: Write scope instead.

The OAuth credential's own tailnet is the default. Localghost asks the installed
`tailscale` CLI for a suffix: an explicit one-label search domain wins, then
this machine's own tailnet short name (`wrk.taildc3ac3.ts.net` becomes `wrk`,
serving `shop.wrk`), and finally the tailnet's MagicDNS label (`taildc3ac3`)
when the short name is a public word. The short name keeps resolving to the
machine itself alongside the suffix. Pass `--tailnet` or `--suffix`
explicitly when those defaults are not the desired values.

A suffix's split-DNS entry applies to the whole tailnet, so share refuses to
replace an existing one — most likely another machine already hosting that
suffix. Machine short names keep hosting machines apart by default; pass a
distinct `--suffix`, or `--takeover` to replace the mapping deliberately. When a
later share step fails, or you press Ctrl+C, the split-DNS entry and saved state
are rolled back so the command can simply be run again. If the Tailscale API
can't be reached for that, the state stays, and `localghost tailscale unshare`
restores the entry once it can.

A suffix can't start with `localhost`, as those names never leave a machine.
One that names a public TLD or reserved zone (`dev`, `com`, `work`, any
two-letter country code, `internal`, …) still routes, but over HTTP only:
even though the root is name-constrained, an anchor scoped to a real TLD could
impersonate real websites on every machine that trusts it, so no tailnet
authority is minted for such a suffix. Requests are still encrypted by the
tailnet's WireGuard tunnel; what is lost is the browser's secure context
(service workers, `crypto.subtle`, camera access) and the trust details on
the `localghost.<suffix>` page. `share`, `hub up`, and `localghost tailscale status` say so, the
last in place of the trust command a private suffix shows. Detection never picks a public label; one has to
be passed as `--suffix` deliberately. Choose a private label such as
`tail1234` for trusted HTTPS.

Share performs four bounded operations:

1. bootstraps the localhost and tailnet HTTPS authorities and downloads the
   gateway's image, or [builds it](operations.md#start-or-reconcile) if it can't;
2. creates a single-use, ten-minute auth key — after that, so a slow download
   or build cannot outlive it — and enrolls a persistent tagged
   `localghost-<machine>` userspace node, named after this machine's tailnet
   name (its hostname when the `tailscale` CLI is unavailable);
3. adds [split DNS](https://tailscale.com/docs/reference/dns-in-tailscale) for
   `tail1234`, preserving the previous suffix mapping; and
4. starts the gateway and suffix-specific HTTPS provider with the hub.

The OAuth access token and auth key are never saved, and the Client secret is
kept only in the system keyring. Localghost stores the tailnet name, suffix,
gateway addresses, device tag, and previous split-DNS map in its state
directory so it can remove its split-DNS entry on unshare without discarding
unrelated changes made later.

Every client must trust this hub's development roots once:

```sh
localghost trust install
```

When the hub is shared, the standard trust command installs both the
`.localhost` root and the active tailnet root. It downloads the latter from
`http://localghost.tail1234` over the tailnet. Private CA keys never leave Docker volumes.

On another device, name the hub — by its suffix, its machine, or its
gateway device:

```sh
uvx localghost tailscale trust tail1234
```

That finds the hub without DNS. The local Tailscale client's network map,
which the coordination server signs off on, lists each online device tagged
`tag:localghost` with its tailnet addresses; localghost asks each gateway at
its address which suffix and root it serves, and WireGuard guarantees which
device answered. Split DNS, which anyone who can edit the tailnet's DNS
settings could point anywhere, plays no part. The setup output names the
device it trusted. With no name and a single hub online, that hub is trusted.

A suffix is only what a gateway claims, so when two hubs claim the same one
the command refuses to choose and lists them; name the device instead
(`localghost-<machine>`), which MagicDNS keeps unique across the tailnet.
What this trusts in the end is the tailnet itself: faking a hub takes control
of its gateway device, or the admin rights to replace it.

Without the tailscale CLI there is no network map to ask, so the command
falls back to downloading from `http://localghost.tail1234` by DNS and warns
that it did. Pin the fingerprint there: a successful share — and
`localghost tailscale status` afterwards — prints it beneath the trust
command, and the download is installed only if it matches:

```sh
uvx localghost tailscale trust tail1234 --fingerprint SHA256:1A2B…
```

A colleague's untooled laptop can open `http://localghost.tail1234` in a
browser instead: the hub's page shows the trust command, the expected
fingerprint, and a direct link to the root certificate for manual
installation. Read over the tailnet, it lists only running projects, linked
under the suffix and without their local folders; stopped projects stay this
machine's business. The older `http://trust.tail1234` is deprecated: it still
serves the root to earlier CLIs and redirects browsers to the hub's page.

### Trust it on a phone

A phone can't run the CLI, so it installs the root by hand. Without it the
browser rejects `https://<app>.tail1234`, and with it go everything that needs
a secure context: service workers, passkeys (WebAuthn), camera access. Open
`http://localghost.tail1234` on the phone: its "Trust this hub on your phone"
section has the download, the fingerprint and the steps. On a phone the page
puts that section first, with your phone's steps open; on a computer it is
folded under the trust command, and a link to `#phone` unfolds it. The gateway asks
Tailscale which device sent the request, so even an iPad, whose Safari passes
as a Mac, gets its own steps; other requests fall back to the browser's
User-Agent.

- **Android:** download the root, then Settings → Security (or Security &
  privacy) → Encryption & credentials → Install a certificate → CA
  certificate, and pick `localghost-tail1234-root.crt`. A screen lock is
  required, and vendors word the menus differently. To confirm it took, look
  under Encryption & credentials → Trusted credentials → User; tapping the
  downloaded file only reopens the installer. Chrome and Brave trust it at
  once; Firefox needs its "Use third party CA certificates" setting.
- **iPhone and iPad:** open the page in Safari, download the root and allow
  the profile, then Settings → Profile Downloaded → Install, then Settings →
  General → About → Certificate Trust Settings and turn on full trust for it.

The root is served at `http://localghost.tail1234/root.crt` as a DER
certificate (`application/x-x509-ca-cert`). The phone fetches it over plain
HTTP, and split DNS decides which device answers that name, so **compare the
fingerprint** the page shows with the one `localghost tailscale status` prints
on the hosting machine before installing; that copy comes from the hub's own
state, not DNS. Phones show the fingerprint as colon-separated pairs in the
certificate's details, and the page prints both forms.

The root can only vouch for names under `.tail1234`: its Name Constraints
extension says so and is marked critical, so a phone that trusts it trusts
nothing else. The `.localhost` root, which has no such constraint, is never
offered to a phone.

Trusting a root again replaces the one this client had for that suffix; the
superseded certificate leaves the trust stores first, and the `.localhost`
root is never disturbed.

## What applications receive

A tailnet request reaches the application like a local one, on the same
route, with two differences. The requesting device's tailnet address, such as
`100.101.102.103`, arrives in `X-Real-Ip` and `X-Forwarded-For` instead of
`127.0.0.1`. And the person behind the device arrives in the
`Tailscale-User-Login`, `Tailscale-User-Name` and `Tailscale-User-Profile-Pic`
headers Tailscale Serve would set, so an application can recognize a
teammate without a sign-in of its own. See
[Tailnet identity](integrating-applications.md#tailnet-identity) for the
values, tagged devices, and what to trust.

An application that checks host names has to allow its tailnet one.
`localghost run` passes every name it has in
[`LOCALGHOST_HOSTS`](integrating-applications.md#the-names-an-application-has)
for its settings to read. For a Django project it runs with `manage.py` itself, it
also warns if the settings leave one out.

### Vite

Vite refuses host names it wasn't told about, with `403` and "This host is not
allowed". While the hub is shared, `localghost run` allows names under the
suffix through `__VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS`, which Vite 6.1 and later
adds to the project's own `server.allowedHosts`. If you have set that variable in
your shell, `run` leaves it as it is; it replaces one set only in a Compose
project's `.env`. `localghost restart` an application that was
running before you shared the hub or changed its suffix.

Under a [public suffix](#share-it) such as `dev`, where others can own names, only
the application's own are allowed. A Compose project with several needs Vite 8.1,
the first to read more than one.

A container only sees the variables its service lists, so a Compose service
running Vite needs this once, with no value:

```yaml
    environment:
      __VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS:
```

`localghost run` fills it in, and warns if the line is missing from a service
that runs `vite` or uses its port, 5173. A plain
`docker compose up` leaves it unset, as it is for anyone who isn't sharing a hub.
For an older Vite, add the name to `server.allowedHosts` instead.

## Keep an application off the tailnet

Sharing the hub shares every application on it. To keep one on this machine, set
`tailnet` in its `.localghost.toml`, or in the uncommitted
`.localghost.local.toml` beside it:

```toml
[run]
tailnet = false
```

If it is running, `localghost restart` it: the setting applies when an
application starts. It keeps its `.localhost` URL, gets no tailnet one, and isn't
listed on the hub's page at `localghost.<suffix>`.

A Compose project's containers are started by Compose, so each routed service
carries the choice as a label instead:

```yaml
    labels:
      - "io.localghost.tailnet=false"
```

`localghost save --extend` adds it for the one service it routes when the setting
is in `.localghost.toml`; label any others by hand. While the setting is there,
`localghost run` and `restart` refuse to start the project if any routed service
lacks the label. The label alone is enough for one started with
`docker compose up`, and lets you keep one service of a project off the tailnet
and share the rest. A route that uses the same router or service name as one kept
off the tailnet isn't shared either, as Traefik would mix the two.

A [forward](running-host-apps.md#forwarding-a-running-server) has no settings of
its own, so it is always shared.

## Operate and unshare it

Normal commands continue to own the hub:

```sh
localghost tailscale status
localghost                 # reconciles localhost and tailnet hosting
localghost hub down        # stops both
```

A foreground `localghost run` pins both URLs to the bottom of the terminal —
`https://shop.localhost · https://shop.tail1234` — so the tailnet address stays
visible for other devices while the application runs.

The gateway carries a Docker healthcheck that reports healthy only once its
tailnet node is enrolled and every listener is up. `localghost tailscale
status` includes that observed state as `Gateway health`, so a gateway that
died after share shows up there rather than as a timeout on another device.
Routers that cannot be mirrored (custom labels without explicit service and
entrypoints) appear there as `Localhost-only routers`.

An unreachable tailnet never blocks local work: when the hub starts but only
the gateway fails its healthcheck, `localghost` warns and carries on with the
`.localhost` routes while the gateway keeps retrying in the background.

To restore the DNS configuration that existed at share time and remove the
gateway from the running hub:

```sh
localghost tailscale unshare
```

The OAuth credential stays in the system keyring, so sharing again needs no
setup; unshare says so and how to remove it with `--forget-credential`.
(`enable` and `disable` still work as deprecated names for `share` and
`unshare`.)

Unsharing deliberately does not delete the offline machine record. Remove the
tagged `localghost-<machine>` device from the
[Machines](https://console.tailscale.com/admin/machines) page after
you have confirmed it is the expected node. Trust installed on other clients
is also left in place; run `localghost trust remove` on each to revoke it.

### Switch to another suffix

Run share again with the new suffix while the hub is shared:

```sh
localghost tailscale share --suffix wrk
```

Without `--suffix`, share detects the suffix again, so after renaming this
machine in the admin console a plain `localghost tailscale share` moves the
routes to the new short name. That applies to a suffix chosen with
`--suffix` too; when detection gives the current suffix, share just reports
that the hub is already shared.

The gateway keeps its device, addresses, tailnet, and tag, so no auth key is
created and nothing new appears in the admin console. The new suffix's split
DNS entry points at the gateway, and in the same change the old suffix gets
back whatever it resolved to before sharing. The hub is recreated to answer
for the new names. The same `--takeover` rule applies to the new suffix, and
if the hub fails to start, or you press Ctrl+C, the switch is rolled back to the
old suffix. The stored credential is used and kept.

Each suffix has its own HTTPS root, because a root may only sign names under
its suffix. Other machines therefore run the printed `localghost tailscale
trust` command for the new suffix, and `localghost trust remove` if they
should stop trusting the old one.

A hub shared before gateways were named after the machine keeps its
`localghost-<suffix>` device across switches; unshare and share again to
enroll one named after the machine.

While the hub is shared, `localghost trust remove` on the hosting
machine removes local trust but the hub keeps serving HTTPS — tailnet TLS
terminates on Traefik — so a full downgrade needs `localghost tailscale
unshare` first.

## Scope and limitations

The first implementation supports one Tailscale tailnet and one suffix. It is
a mesh-only path: the gateway is reachable only through Tailscale, with no
public ingress, Funnel, Serve, or LAN listener. Anyone authorized to reach the
tagged gateway can reach the development applications it routes, so apply a
tailnet ACL or grant appropriate for your development group and data.

This feature mirrors Docker-label routes generated by localghost. Custom
routers must use literal Traefik `Host` rules for `.localhost` plus explicit service and
entrypoint labels to be mirrored safely; unsupported rules remain localhost
only and are reported by the provider.

A tailnet device is only given names under the suffix. Asking the gateway for a
name with `.localhost` in it, a bare name or an address gets a 404. A custom route
that matches anything else, such as ``Host(`shop.example.com`)`` or a rule with no
host at all, isn't under localghost's control: it answers whoever reaches the hub
and asks for it.
