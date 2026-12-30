"""Persistent configuration and scoped Tailscale API operations."""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import socket
import subprocess
import urllib.parse
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from .feedback import COMMAND
from .paths import state_directory
from .records import checked

API_ROOT = "https://api.tailscale.com/api/v2"
TOKEN_URL = f"{API_ROOT}/oauth/token"
OAUTH_CONSOLE_URL = "https://console.tailscale.com/admin/settings/trust-credentials"
POLICY_CONSOLE_URL = "https://console.tailscale.com/admin/acls/file"
MACHINES_CONSOLE_URL = "https://console.tailscale.com/admin/machines"
DNS_CONSOLE_URL = "https://console.tailscale.com/admin/dns"
KEYRING_SERVICE = "localghost-tailscale"
_SUFFIX = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


class TailscaleError(RuntimeError):
    """An actionable Tailscale configuration failure."""


class APIError(TailscaleError):
    """A Tailscale API rejection carrying its HTTP status code."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class TailscaleState:
    tailnet: str
    suffix: str
    gateway_ips: tuple[str, ...]
    previous_split_dns: dict[str, list[str]]
    tag: str = "tag:localghost"
    # The gateway device is localghost-<node>. State saved before the node
    # was named used the suffix, and keeps it so the device and its state
    # volume carry over.
    node: str | None = None

    @property
    def node_label(self) -> str:
        return self.node or self.suffix

    @property
    def https(self) -> bool:
        """Whether the tailnet routes terminate TLS.

        A root name-constrained to a public suffix could still sign leaves for
        real websites, so such suffixes never get a tailnet authority and the
        gateway serves plain HTTP inside the WireGuard tunnel instead.
        """
        return not suffix_is_public(self.suffix)


def state_path() -> Path:
    return state_directory() / "tailscale.json"


def load_state() -> TailscaleState | None:
    path = state_path()
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        state = checked(
            TailscaleState(
                tailnet=value["tailnet"],
                suffix=value["suffix"],
                gateway_ips=tuple(value["gateway_ips"]),
                previous_split_dns=value["previous_split_dns"],
                tag=value.get("tag", "tag:localghost"),
                node=value.get("node"),
            )
        )
        return replace(state, suffix=validate_suffix(state.suffix, saved=True))
    except OSError as exc:
        raise TailscaleError(
            f"could not read the saved Tailscale state in {path}: {exc.strerror}"
        ) from exc
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise TailscaleError(
            f"invalid saved Tailscale state in {path}: {exc}; remove that file, "
            f"then run `{COMMAND} tailscale share` to share again"
        ) from exc


# Every name an application is served at, for its own settings to read.
HOSTS = "LOCALGHOST_HOSTS"
# Vite 6.1 and later adds this to the hosts a project allows.
VITE_ALLOWED_HOSTS = "__VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS"


def application_environment(
    hostnames: Iterable[str], shared: Iterable[str]
) -> dict[str, str]:
    """This process's environment, with the names an application is served at.

    `hostnames` are without their suffix, and `shared` are those that tailnet
    hosting would share. Vite answers `.localhost` names but refuses any other
    it wasn't given. A value already set for it is left alone: before 8.1 it
    reads that as one host, commas and all.
    """
    environment = os.environ.copy()
    try:
        state = load_state()
    except TailscaleError:
        state = None
    on_tailnet = [f"{name}.{state.suffix}" for name in shared] if state else []
    environment[HOSTS] = ",".join(
        [*(f"{name}.localhost" for name in hostnames), *on_tailnet]
    )
    if on_tailnet and not environment.get(VITE_ALLOWED_HOSTS):
        environment[VITE_ALLOWED_HOSTS] = (
            # Anyone could own a name under it, so allow no more than is routed.
            ",".join(on_tailnet)
            if suffix_is_public(state.suffix)
            # One value for every name, so that any Vite can read it.
            else f".{state.suffix}"
        )
    return environment


def save_state(state: TailscaleState) -> None:
    path = state_path()
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".tailscale-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(asdict(state), stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def remove_state() -> None:
    state_path().unlink(missing_ok=True)


@dataclass(frozen=True)
class Credential:
    client_id: str
    client_secret: str


def store_credential(client_id: str, client_secret: str) -> bool:
    """Save the OAuth credential in the system keyring; report success."""
    import keyring
    from keyring.errors import KeyringError

    try:
        keyring.set_password(KEYRING_SERVICE, "client-id", client_id)
        keyring.set_password(KEYRING_SERVICE, "client-secret", client_secret)
    except KeyringError:
        return False
    return True


def load_credential() -> Credential | None:
    import keyring
    from keyring.errors import KeyringError

    try:
        client_id = keyring.get_password(KEYRING_SERVICE, "client-id")
        client_secret = keyring.get_password(KEYRING_SERVICE, "client-secret")
    except KeyringError:
        return None
    if not client_id or not client_secret:
        return None
    return Credential(client_id, client_secret)


def delete_credential() -> bool:
    """Remove the stored OAuth credential; report whether any was there."""
    import keyring
    from keyring.errors import KeyringError

    deleted = False
    for name in ("client-id", "client-secret"):
        with suppress(KeyringError):
            keyring.delete_password(KEYRING_SERVICE, name)
            deleted = True
    return deleted


# "localghost-" plus the suffix must still fit in one 63-character DNS label
# when it becomes the gateway hostname.
_SUFFIX_LIMIT = 63 - len("localghost-")

# The tailnet root is name-constrained to exactly the suffix, so the one
# remaining way to mint a root for real websites is choosing a real TLD as
# the suffix. Every ccTLD is exactly two letters, and this best-effort list
# covers the reserved names and common gTLDs; MagicDNS labels like tail1234
# are unaffected. Such suffixes still route, but over HTTP only.
_PUBLIC_OR_RESERVED = frozenset(
    "localhost local internal home corp lan mail arpa onion test example "  # noqa: SIM905
    "invalid alt zip mov "
    "com net org edu gov mil int info biz name pro mobi asia tel dev app xyz "
    "online site tech store shop blog cloud page link live art bank club "
    "design digital email fun games group host life media network news one "
    "ooo party plus press pub red rocks run social software solutions space "
    "studio systems team today tools top video vip web website wiki work "
    "works world zone new day city eco law men ninja".split()
)


def suffix_is_public(value: str) -> bool:
    """Whether the suffix is (or plausibly is) a public or reserved DNS name."""
    value = value.removesuffix(".").lower()
    return len(value) == 2 or value in _PUBLIC_OR_RESERVED


def validate_suffix(value: str, *, saved: bool = False) -> str:
    """`saved`: chosen by an earlier version, so it must still load to be undone."""
    value = value.removesuffix(".").lower()
    if not _SUFFIX.fullmatch(value):
        raise ValueError("suffix must be one DNS label (for example, tail1234)")
    if len(value) > _SUFFIX_LIMIT:
        raise ValueError(
            f"suffix must be at most {_SUFFIX_LIMIT} characters so the "
            f"localghost-{{suffix}} gateway hostname stays one DNS label"
        )
    if value.startswith("localhost") and not saved:
        # The hub refuses tailnet devices any name that could be a local one.
        raise ValueError(
            "suffix can't start with 'localhost', whose names stay on this machine; "
            "choose another with --suffix"
        )
    return value


def default_node() -> str:
    """Name the gateway after this machine, as one DNS label.

    The machine's own tailnet name wins, so the gateway sits beside it in the
    admin console; the OS hostname covers a host without the tailscale CLI.
    """
    name = ""
    with suppress(FileNotFoundError, json.JSONDecodeError, AttributeError):
        result = subprocess.run(
            ["tailscale", "status", "--json"],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            name = json.loads(result.stdout).get("Self", {}).get("DNSName") or ""
    name = (name or socket.gethostname()).split(".", 1)[0].lower()
    label = re.sub(r"[^a-z0-9-]+", "-", name).strip("-")[:_SUFFIX_LIMIT]
    return label.rstrip("-") or "gateway"


def _private_suffix(value: str) -> str:
    value = validate_suffix(value)
    if suffix_is_public(value):
        raise ValueError(f"suffix .{value} is a public or reserved DNS name")
    return value


def detect_suffix() -> str:
    """Choose a suffix from the local Tailscale client's DNS view.

    An explicit one-label search domain wins, then this machine's own tailnet
    short name (``wrk`` for ``wrk.taildc3ac3.ts.net``), which differs per
    hosting machine and matches the gateway's device name. The tailnet's
    MagicDNS label (``taildc3ac3``) is the fallback. The short name still
    resolves to the machine itself alongside the suffix. Public or reserved
    labels are skipped: they would silently downgrade the tailnet routes to
    HTTP, so they must be chosen explicitly.
    """
    try:
        result = subprocess.run(
            ["tailscale", "dns", "status", "--json"],
            check=False,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise TailscaleError(
            "pass --suffix because the tailscale CLI is unavailable"
        ) from exc
    if result.returncode == 0:
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError:
            payload = {}
        candidates = payload.get("SearchDomains") or []
        for candidate in candidates:
            candidate = str(candidate).removesuffix(".")
            if "." not in candidate:
                with suppress(ValueError):
                    return _private_suffix(candidate)
        tailnet = payload.get("CurrentTailnet") or {}
        for name in (tailnet.get("SelfDNSName"), tailnet.get("MagicDNSSuffix")):
            if not name:
                continue
            with suppress(ValueError):
                return _private_suffix(str(name).split(".", 1)[0])
    raise TailscaleError("could not detect a short tailnet suffix; pass --suffix")


class API:
    def __init__(self, token: str):
        self.token = token

    @classmethod
    def authenticate(cls, client_id: str, client_secret: str) -> API:
        credentials = base64.b64encode(
            f"{client_id}:{client_secret}".encode()
        ).decode()
        payload = urllib.parse.urlencode(
            {"grant_type": "client_credentials"}
        ).encode()
        value = _request(
            TOKEN_URL,
            method="POST",
            data=payload,
            headers={
                "Authorization": f"Basic {credentials}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        try:
            return cls(value["access_token"])
        except (KeyError, TypeError) as exc:
            raise TailscaleError(
                "Tailscale OAuth response contained no access token"
            ) from exc

    def _call(self, path: str, *, method: str = "GET", body: Any = None) -> Any:
        data = None if body is None else json.dumps(body).encode()
        return _request(
            f"{API_ROOT}{path}",
            method=method,
            data=data,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
        )

    def create_auth_key(self, tailnet: str, tag: str) -> str:
        tailnet = urllib.parse.quote(tailnet, safe="")
        try:
            value = self._call(
                f"/tailnet/{tailnet}/keys",
                method="POST",
                body={
                    "capabilities": {
                        "devices": {
                            "create": {
                                "reusable": False,
                                "ephemeral": False,
                                "preauthorized": True,
                                "tags": [tag],
                            }
                        }
                    },
                    "expirySeconds": 600,
                },
            )
        except APIError as exc:
            if exc.code == 400 and "tag" in str(exc):
                raise TailscaleError(
                    f"Tailscale rejected the device tag: add {tag} to tagOwners "
                    f"in the policy file ({POLICY_CONSOLE_URL}), for example: "
                    f'"tagOwners": {{"{tag}": ["autogroup:admin"]}}'
                ) from exc
            if exc.code == 403:
                raise TailscaleError(
                    f"the OAuth credential may not create auth keys: it needs the "
                    f"Auth Keys: Write scope with {tag} selected (Trust "
                    f"credentials page, {OAUTH_CONSOLE_URL})"
                ) from exc
            raise
        try:
            return value["key"]
        except (KeyError, TypeError) as exc:
            raise TailscaleError("Tailscale did not return an auth key") from exc

    @staticmethod
    def _dns_scope_guidance(exc: APIError) -> APIError:
        if exc.code == 403:
            return APIError(
                exc.code,
                "the OAuth credential lacks the DNS: Write scope; recreate it on the "
                f"Trust credentials page ({OAUTH_CONSOLE_URL})",
            )
        return exc

    def split_dns(self, tailnet: str) -> dict[str, list[str]]:
        tailnet = urllib.parse.quote(tailnet, safe="")
        try:
            value = self._call(f"/tailnet/{tailnet}/dns/split-dns")
        except APIError as exc:
            raise self._dns_scope_guidance(exc) from exc
        if not isinstance(value, dict) or any(
            not isinstance(domain, str)
            or not isinstance(addresses, list)
            or any(not isinstance(address, str) for address in addresses)
            for domain, addresses in value.items()
        ):
            raise TailscaleError("unexpected Tailscale DNS response")
        return value

    def update_split_dns(
        self, tailnet: str, value: dict[str, list[str] | None]
    ) -> None:
        tailnet = urllib.parse.quote(tailnet, safe="")
        try:
            self._call(
                f"/tailnet/{tailnet}/dns/split-dns", method="PATCH", body=value
            )
        except APIError as exc:
            raise self._dns_scope_guidance(exc) from exc


# A root certificate PEM is around a kilobyte; anything near this cap is not
# one.
_MAX_ROOT_BYTES = 65536


def _request_errors() -> tuple[type[Exception], ...]:
    """What `urlopen`, and reading its answer, raise when there is none.

    A failure to connect is a URLError, which is an OSError. One after that, such
    as a server hanging up, isn't wrapped, and can be either of these.
    """
    import http.client

    return (OSError, http.client.HTTPException)


def fetch_public_root(suffix: str, gateway_ips: tuple[str, ...] = ()) -> bytes:
    import urllib.request

    suffix = validate_suffix(suffix)
    # trust.<suffix> is deprecated, but hubs older than localghost.<suffix>
    # serve the root only there.
    hosts = (f"localghost.{suffix}", f"trust.{suffix}")
    attempts = (
        [(address, host) for address in gateway_ips for host in hosts]
        if gateway_ips
        else [(host, host) for host in hosts]
    )
    last_error: Exception | None = None
    for candidate, host in attempts:
        try:
            address = str(ipaddress.ip_address(candidate))
            if ":" in address:
                address = f"[{address}]"
        except ValueError:
            address = candidate
        url = f"http://{address}/.well-known/localghost/root.pem"
        request = urllib.request.Request(url, headers={"Host": host})
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                value = response.read(_MAX_ROOT_BYTES + 1)
        except _request_errors() as exc:
            last_error = exc
            continue
        if len(value) > _MAX_ROOT_BYTES:
            raise TailscaleError(
                f"the .{suffix} gateway returned an oversized root certificate"
            )
        return value
    raise TailscaleError(
        f"could not download the localghost root from the .{suffix} gateway"
    ) from last_error


@dataclass(frozen=True)
class TailnetHub:
    """A localghost gateway as this client's own network map names it."""

    name: str
    addresses: tuple[str, ...]
    suffix: str = ""
    root: bytes = b""

    @property
    def label(self) -> str:
        return self.name.split(".", 1)[0]

    def answers_to(self, target: str) -> bool:
        """Whether `target` names this hub: its node, its machine, or suffix."""
        target = target.lower().removesuffix(".")
        return target in (
            self.name, self.label, self.label.removeprefix("localghost-"), self.suffix
        )  # fmt: skip


def _network_map_peers() -> dict | None:
    """The peers in this client's network map; None without a tailscale CLI."""
    try:
        result = subprocess.run(
            ["tailscale", "status", "--json"],
            check=False,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        return None
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout).get("Peer") or {}
    except (json.JSONDecodeError, AttributeError):
        return None


def tag_in_use(tag: str) -> bool:
    """Whether a device in this client's network map, online or not, has tag.

    A device can only carry a tag its owner allowed, so this proves the
    policy file once allowed it. False proves nothing: the policy may hide
    tagged devices from this client.
    """
    peers = _network_map_peers() or {}
    return any(tag in (peer.get("Tags") or ()) for peer in peers.values())


def tailnet_hubs(tag: str = "tag:localghost") -> list[TailnetHub] | None:
    """The online localghost gateways in this client's network map.

    The names and addresses come from the coordination server through the
    local Tailscale client, not from DNS, so split DNS cannot redirect them.
    None means there is no tailscale CLI to ask.
    """
    peers = _network_map_peers()
    if peers is None:
        return None
    hubs = [
        TailnetHub(
            str(peer["DNSName"]).lower().removesuffix("."),
            tuple(str(address) for address in peer.get("TailscaleIPs") or ()),
        )
        for peer in peers.values()
        if peer.get("Online")
        and peer.get("DNSName")
        and tag in (peer.get("Tags") or ())
    ]
    return sorted(hubs, key=lambda hub: hub.name)


def describe_hub(hub: TailnetHub) -> TailnetHub:
    """Ask a gateway, at its tailnet address, which suffix and root it serves.

    The connection goes to an address from the network map, so WireGuard
    vouches for the node that answers; nothing here relies on DNS.
    """
    import urllib.request

    for address in hub.addresses:
        host = f"[{address}]" if ":" in address else address
        url = f"http://{host}/.well-known/localghost/hub.json"
        try:
            with urllib.request.urlopen(url, timeout=15) as response:
                raw = response.read(_MAX_ROOT_BYTES + 1)
        except _request_errors():
            continue
        if len(raw) > _MAX_ROOT_BYTES:
            raise TailscaleError(f"{hub.name} returned an oversized description")
        try:
            payload = json.loads(raw)
            suffix = validate_suffix(str(payload["suffix"]))
            root = str(payload["root"]).encode()
        except (ValueError, KeyError, TypeError) as exc:
            raise TailscaleError(
                f"{hub.name} returned an unreadable description"
            ) from exc
        return replace(hub, suffix=suffix, root=root)
    raise TailscaleError(
        f"{hub.name} did not describe itself; its hub may predate this, or route "
        "an HTTP-only suffix"
    )


def _request(
    url: str, *, method: str, data: bytes | None, headers: dict[str, str]
) -> Any:
    import urllib.error
    import urllib.request

    request = urllib.request.Request(url, method=method, data=data, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        with suppress(*_request_errors()):
            detail = exc.read().decode(errors="replace").strip()
        raise APIError(
            exc.code, f"Tailscale API returned HTTP {exc.code}: {detail or exc.reason}"
        ) from exc
    except urllib.error.URLError as exc:
        raise TailscaleError(
            f"could not reach the Tailscale API: {exc.reason}"
        ) from exc
    except _request_errors() as exc:
        raise TailscaleError(
            f"lost the connection to the Tailscale API: {exc}"
        ) from exc
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise TailscaleError("Tailscale API returned invalid JSON") from exc
