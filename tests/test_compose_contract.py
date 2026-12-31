import http.server
import json
import os
import queue
import socketserver
import subprocess
import tempfile
import threading
import time
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from localghost import hub_plugins

ROOT = Path(__file__).resolve().parents[1]
TRAEFIK_IMAGE = "traefik:v3.7.7"
PLUGINS = ROOT / "src" / "localghost" / "traefik_plugin"


def compose_model(
    *paths: Path | str,
    profiles: tuple[str, ...] = (),
    stdin: str | None = None,
    **environment: str,
) -> dict:
    command = ["docker", "compose"]
    for path in paths:
        command.extend(["--file", str(path)])
    for profile in profiles:
        command.extend(["--profile", profile])
    command.extend(["config", "--format", "json"])
    result = subprocess.run(
        command,
        check=True,
        capture_output=True,
        encoding="utf-8",
        env={**os.environ, **environment},
        input=stdin,
    )
    return json.loads(result.stdout)


def test_proxy_compose_matches_the_public_contract() -> None:
    model = compose_model(ROOT / "compose.yaml", LOCALGHOST_HTTP_PORT="18081")

    assert model["name"] == "localghost"
    assert set(model["services"]) == {"traefik"}
    assert set(model["networks"]) == {"localghost"}
    assert model["networks"]["localghost"]["name"] == "localghost"

    traefik = model["services"]["traefik"]
    assert traefik["image"] == TRAEFIK_IMAGE
    assert "build" not in traefik
    assert traefik["restart"] == "unless-stopped"
    assert set(traefik["networks"]) == {"localghost"}

    assert set(traefik["command"]) == {
        "--api.dashboard=true",
        "--api.insecure=false",
        "--entrypoints.web.address=:80",
        "--entrypoints.web.transport.lifecycle.gracetimeout=1s",
        "--global.checknewversion=false",
        "--global.sendanonymoususage=false",
        "--ping=true",
        "--providers.docker=true",
        "--providers.docker.exposedbydefault=false",
        "--providers.docker.network=localghost",
        "--providers.providersthrottleduration=100ms",
        "--serverstransport.forwardingtimeouts.dialtimeout=3s",
        "--experimental.localplugins.localghostFallback.modulename=github.com/SmileyChris/traefik-localghost-fallback",
        "--experimental.localplugins.localghostClient.modulename=github.com/SmileyChris/traefik-localghost-client",
        "--entrypoints.web.http.middlewares=localghost-client@docker",
    }
    assert traefik["healthcheck"]["test"] == [
        "CMD",
        "traefik",
        "healthcheck",
        "--ping",
    ]

    assert traefik["ports"] == [
        {
            "mode": "ingress",
            "host_ip": "127.0.0.1",
            "target": 80,
            "published": "18081",
            "protocol": "tcp",
        }
    ]
    assert not any(port["target"] == 8080 for port in traefik["ports"])

    socket_mount = next(
        volume
        for volume in traefik["volumes"]
        if volume["target"] == "/var/run/docker.sock"
    )
    assert socket_mount["source"] == "/var/run/docker.sock"
    assert socket_mount["type"] == "bind"
    assert socket_mount["read_only"] is True
    assert plugin_mount(traefik) == PLUGINS

    labels = traefik["labels"]
    assert labels["traefik.enable"] == "true"
    assert labels["traefik.docker.network"] == "localghost"
    assert labels[
        "traefik.http.routers.localghost-dashboard.service"
    ] == "api@internal"
    assert labels[
        "traefik.http.routers.localghost-dashboard.rule"
    ] == "Host(`traefik.localhost`)"
    assert labels[
        "traefik.http.middlewares.localghost-dashboard-redirect.redirectregex.replacement"
    ] == "http://$${1}/dashboard/"
    assert labels["traefik.http.routers.localghost-fallback.rule"] == "HostRegexp(`.+`)"
    assert labels["traefik.http.routers.localghost-fallback.priority"] == "1"
    assert labels["traefik.http.routers.localghost-fallback.entrypoints"] == "web"
    assert labels["traefik.http.routers.localghost-fallback.service"] == "noop@internal"
    assert (
        labels["traefik.http.routers.localghost-fallback.middlewares"]
        == "localghost-fallback"
    )
    assert (
        labels[
            "traefik.http.middlewares.localghost-fallback.plugin.localghostFallback.registryPath"
        ]
        == "/var/lib/localghost-registry"
    )
    assert (
        labels[
            "traefik.http.middlewares.localghost-client.plugin.localghostClient.routesPath"
        ]
        == "/proc/net/route"
    )
    # The self-contained hub carries no user state.
    assert not any(
        "localghost-registry" in str(volume) for volume in traefik["volumes"]
    )


def plugin_mount(service: dict) -> Path:
    """Where a service has Traefik's plugins from, which it can't change."""
    (mount,) = (
        volume for volume in service["volumes"] if volume["target"] == "/plugins-local"
    )
    assert mount["type"] == "bind"
    assert mount["read_only"] is True
    # A folder that is gone fails the start. By default Docker makes an empty one,
    # which belongs to root.
    assert mount["bind"] == {"create_host_path": False}
    return Path(mount["source"])


def test_packaged_proxy_mounts_registry_and_serves_fallback(tmp_path) -> None:
    model = compose_model(
        ROOT / "src" / "localghost" / "proxy_compose.yaml",
        LOCALGHOST_HTTP_PORT="18081",
        LOCALGHOST_REGISTRY_DIR=str(tmp_path),
    )
    traefik = model["services"]["traefik"]
    assert (
        "--experimental.localplugins.localghostFallback.modulename="
        "github.com/SmileyChris/traefik-localghost-fallback" in traefik["command"]
    )
    labels = traefik["labels"]
    assert labels["traefik.http.routers.localghost-fallback.priority"] == "1"
    mounts = {
        (volume["source"], volume["target"], not volume.get("read_only", False))
        for volume in traefik["volumes"]
        if volume["target"] == "/var/lib/localghost-registry"
    }
    assert mounts == {(str(tmp_path), "/var/lib/localghost-registry", False)}


def test_https_proxy_adds_secure_fallback_router(tmp_path) -> None:
    model = compose_model(
        ROOT / "src" / "localghost" / "proxy_compose.yaml",
        ROOT / "src" / "localghost" / "proxy_compose_https.yaml",
        LOCALGHOST_HTTP_PORT="18081",
        LOCALGHOST_REGISTRY_DIR=str(tmp_path),
    )
    labels = model["services"]["traefik"]["labels"]
    assert (
        labels["traefik.http.routers.localghost-fallback-secure.entrypoints"]
        == "websecure"
    )
    assert (
        labels["traefik.http.routers.localghost-fallback-secure.rule"]
        == "HostRegexp(`.+`)"
    )
    assert labels["traefik.http.routers.localghost-fallback-secure.priority"] == "1"
    assert labels["traefik.http.routers.localghost-fallback-secure.tls"] == "true"
    assert (
        labels["traefik.http.routers.localghost-fallback-secure.service"]
        == "noop@internal"
    )
    assert (
        labels["traefik.http.routers.localghost-fallback-secure.middlewares"]
        == "localghost-fallback"
    )
    command = model["services"]["traefik"]["command"]
    assert (
        "--experimental.localplugins.localghostFallback.modulename="
        "github.com/SmileyChris/traefik-localghost-fallback" in command
    )
    # The CA provider reads the same registry so remembered hostnames keep
    # certificates after their containers stop.
    assert (
        "--providers.plugin.localghostCA.registrypath=/var/lib/localghost-registry"
        in command
    )


def test_https_proxy_adds_loopback_dashboard_with_secure_redirect() -> None:
    model = compose_model(
        ROOT / "src" / "localghost" / "proxy_compose.yaml",
        ROOT / "src" / "localghost" / "proxy_compose_https.yaml",
        LOCALGHOST_HTTP_PORT="18081",
        LOCALGHOST_HTTPS_PORT="18443",
    )

    traefik = model["services"]["traefik"]
    assert "bootstrap" not in model["services"]
    https_port = next(port for port in traefik["ports"] if port["target"] == 443)
    assert https_port["host_ip"] == "127.0.0.1"
    assert https_port["published"] == "18443"

    labels = traefik["labels"]
    assert labels[
        "traefik.http.routers.localghost-dashboard-secure.middlewares"
    ] == "localghost-dashboard-secure-redirect"
    assert labels[
        "traefik.http.middlewares.localghost-dashboard-secure-redirect.redirectregex.replacement"
    ] == "https://$${1}/dashboard/"

    profiled_model = compose_model(
        ROOT / "src" / "localghost" / "proxy_compose.yaml",
        ROOT / "src" / "localghost" / "proxy_compose_https.yaml",
        profiles=("bootstrap",),
        LOCALGHOST_HTTP_PORT="18081",
        LOCALGHOST_HTTPS_PORT="18443",
    )
    assert profiled_model["services"]["bootstrap"]["profiles"] == ["bootstrap"]


def test_compose_hands_on_the_plugins_as_they_are() -> None:
    model = compose_model(
        ROOT / "src" / "localghost" / "proxy_compose.yaml",
        "-",
        stdin=hub_plugins.compose_file(PLUGINS, "traefik"),
    )

    traefik = model["services"]["traefik"]
    # `config` doubles each `$` of a value in what it prints.
    assert {
        config["target"]: model["configs"][config["source"]]["content"].replace(
            "$$", "$"
        )
        for config in traefik["configs"]
    } == {
        f"/plugins-local/{path.relative_to(PLUGINS).as_posix()}": path.read_text()
        for name in ("*.go", ".traefik.yml", "bootstrap.sh")
        for path in PLUGINS.rglob(name)
        if not path.name.endswith("_test.go")
    }
    # It adds to what the packaged file says of the hub, and replaces none of it.
    assert traefik["labels"]["io.localghost.plugins"]
    assert traefik["labels"]["traefik.enable"] == "true"
    assert traefik["image"] == TRAEFIK_IMAGE


def test_bootstrap_runs_in_the_hubs_own_image() -> None:
    model = compose_model(
        ROOT / "src" / "localghost" / "proxy_compose.yaml",
        ROOT / "src" / "localghost" / "proxy_compose_https.yaml",
        profiles=("bootstrap",),
    )

    bootstrap = model["services"]["bootstrap"]
    # The authority is created by a plugin of Traefik, so no Go toolchain is
    # pulled or run to trust a hub.
    assert bootstrap["image"] == TRAEFIK_IMAGE
    assert "build" not in bootstrap
    assert bootstrap["entrypoint"] == ["/bin/sh", "/plugins-local/bootstrap.sh"]
    assert bootstrap["network_mode"] == "none"
    assert {mount["target"] for mount in bootstrap["volumes"]} == {
        "/var/lib/localghost-root",
        "/var/lib/localghost-ca",
    }


def test_bootstrap_prints_only_the_public_root(monkeypatch, tmp_path) -> None:
    """The real invocation must not mix build output into the certificate."""
    import localghost.cli as cli_module
    from localghost.trust import PublicCertificate

    project = "localghost-contract-test"
    monkeypatch.setattr(cli_module, "PROJECT_NAME", project)
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    try:
        certificate = cli_module._bootstrap_public_root()
    finally:
        subprocess.run(
            [
                "docker",
                "compose",
                "--project-name",
                project,
                "--file",
                str(ROOT / "src" / "localghost" / "proxy_compose.yaml"),
                "--file",
                str(ROOT / "src" / "localghost" / "proxy_compose_https.yaml"),
                "--profile",
                "bootstrap",
                "down",
                "--volumes",
            ],
            check=False,
            capture_output=True,
        )

    assert PublicCertificate.parse(certificate.pem).pem == certificate.pem
    assert (tmp_path / "rootCA.pem").read_bytes() == certificate.pem


def bootstrap(*attempts: str) -> subprocess.CompletedProcess[str]:
    """Run the bootstrap once for each set of options, all in one container."""
    script = "sh /plugins-local/bootstrap.sh"
    return subprocess.run(
        [
            "docker",
            "run",
            "--quiet",
            "--rm",
            "--network=none",
            "--security-opt=label=disable",
            f"--volume={PLUGINS}:/plugins-local:ro",
            "--entrypoint=/bin/sh",
            TRAEFIK_IMAGE,
            "-c",
            "; ".join(f"{script} {options}" for options in attempts),
        ],
        check=False,
        capture_output=True,
        text=True,
    )


def test_bootstrap_keeps_the_authority_that_is_there() -> None:
    where = "--root-path=/tmp/root --signer-path=/tmp/signer"

    result = bootstrap(f"{where} --print-root", f"{where} --print-root", where)

    assert result.returncode == 0, result.stderr
    first, end, second = result.stdout.partition("-----END CERTIFICATE-----\n")
    assert first.startswith("-----BEGIN CERTIFICATE-----")
    assert first + end == second
    assert result.stderr.startswith("bootstrap complete (root SHA256:")
    assert "PRIVATE KEY" not in result.stdout + result.stderr


def test_bootstrap_says_what_went_wrong() -> None:
    result = bootstrap("--suffix=two.labels --print-root")

    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == 'bootstrap failed: invalid DNS suffix "two.labels"\n'

    result = bootstrap("--print-rot")

    assert (result.returncode, result.stdout) == (2, "")
    assert result.stderr == "unknown option: --print-rot\n"


def test_tailscale_overlay_adds_unpublished_gateway_and_suffix_provider() -> None:
    model = compose_model(
        ROOT / "src" / "localghost" / "proxy_compose.yaml",
        ROOT / "src" / "localghost" / "proxy_compose_https.yaml",
        ROOT / "src" / "localghost" / "proxy_compose_tailscale.yaml",
        ROOT / "src" / "localghost" / "proxy_compose_tailscale_https.yaml",
        LOCALGHOST_GATEWAY_IMAGE="gateway:test",
        LOCALGHOST_TAILSCALE_SUFFIX="tail1234",
        LOCALGHOST_LOCALHOST_CA_MODE="tls",
        LOCALGHOST_TAILNET_CA_MODE="tls",
    )

    # Without a node (state saved before nodes were named) the device and its
    # state volume stay keyed by the suffix.
    gateway = model["services"]["tailscale-gateway"]
    assert "ports" not in gateway
    # Compose downloads the image unless it is there, and builds it if it can't.
    assert (gateway["image"], gateway["pull_policy"]) == ("gateway:test", "missing")
    assert gateway["build"]["context"].endswith("/src/localghost/tailscale_gateway")
    assert gateway["read_only"] is True
    # Docker would wait five seconds before it looks at a new gateway at all.
    assert gateway["healthcheck"]["start_interval"] == "500ms"
    assert gateway["cap_drop"] == ["ALL"]
    assert gateway["security_opt"] == ["no-new-privileges:true"]
    assert set(gateway["networks"]) == {"localghost"}
    assert gateway["command"] == [
        "--suffix=tail1234",
        "--hostname=localghost-tail1234",
        "--state-dir=/var/lib/localghost-tailscale",
        "--root-ca=/var/lib/localghost-root/rootCA.pem",
        "--http-target=traefik:80",
        "--https-target=traefik:443",
        "--https-proxy-protocol",
    ]
    root_mount = next(
        mount
        for mount in gateway["volumes"]
        if mount["target"] == "/var/lib/localghost-root"
    )
    assert root_mount == {
        "type": "volume",
        "source": "localghost-tailnet-ca-signer",
        "target": "/var/lib/localghost-root",
        "read_only": True,
        "volume": {},
    }
    # The gateway serves its --root-ca to anyone on the tailnet, phones
    # included, so it must see no other authority: neither the unconstrained
    # .localhost root nor the offline tailnet root and its key.
    assert {mount["source"] for mount in gateway["volumes"]} == {
        "localghost-tailscale-state",
        "localghost-tailnet-ca-signer",
    }
    assert model["volumes"]["localghost-tailscale-state"]["name"] == (
        "localghost-tailscale-state-tail1234"
    )
    assert model["volumes"]["localghost-tailnet-ca-signer"]["name"] == (
        "localghost-tailnet-ca-signer-v2-tail1234"
    )

    command = set(model["services"]["traefik"]["command"])
    # Traefik believes what the gateway says about the tailnet client:
    # forwarded headers on plain HTTP, a PROXY header on the TLS passthrough.
    private = "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7"
    assert f"--entrypoints.web.forwardedheaders.trustedips={private}" in command
    assert f"--entrypoints.websecure.proxyprotocol.trustedips={private}" in command
    assert "--providers.plugin.localghostCA.domainsuffix=localhost" in command
    assert "--providers.plugin.localghostTailnetCA.domainsuffix=tail1234" in command
    assert "--providers.plugin.localghostTailnetCA.mode=tls" in command
    assert "--providers.plugin.localghostCA.mode=tls" in command
    assert (
        "--experimental.localplugins.localghostTailnetCA.modulename="
        "github.com/SmileyChris/traefik-localghost-tailnet-ca"
    ) in command
    # The overlay replaces the whole Traefik command, so it must carry the
    # ghost-page pieces the HTTPS overlay adds or the fallback middleware
    # references a plugin that was never loaded.
    assert (
        "--providers.plugin.localghostCA.registrypath=/var/lib/localghost-registry"
    ) in command
    assert (
        "--experimental.localplugins.localghostFallback.modulename="
        "github.com/SmileyChris/traefik-localghost-fallback"
    ) in command


def test_public_suffix_tailscale_overlay_serves_http_only() -> None:
    model = compose_model(
        ROOT / "src" / "localghost" / "proxy_compose.yaml",
        ROOT / "src" / "localghost" / "proxy_compose_tailscale.yaml",
        LOCALGHOST_GATEWAY_IMAGE="gateway:test",
        LOCALGHOST_TAILSCALE_SUFFIX="work",
        LOCALGHOST_TAILSCALE_NODE="t16",
        LOCALGHOST_LOCALHOST_CA_MODE="http",
        LOCALGHOST_TAILNET_CA_MODE="http",
    )

    # The device and its state follow the node; the suffix is only routing.
    gateway = model["services"]["tailscale-gateway"]
    assert gateway["command"] == [
        "--suffix=work",
        "--hostname=localghost-t16",
        "--state-dir=/var/lib/localghost-tailscale",
        "--http-target=traefik:80",
    ]
    assert all(
        mount["target"] != "/var/lib/localghost-root" for mount in gateway["volumes"]
    )
    assert model["volumes"]["localghost-tailscale-state"]["name"] == (
        "localghost-tailscale-state-t16"
    )
    assert "localghost-tailnet-ca-signer" not in model["volumes"]
    assert "localghost-tailnet-ca-root" not in model["volumes"]
    assert "bootstrap" not in model["services"]

    # Routers are still mirrored onto .work by the tailnet provider, but both
    # providers run without a signer: no certificates, nothing to trust.
    command = set(model["services"]["traefik"]["command"])
    # Plain HTTP is the whole tailnet path here, so it is where the gateway's
    # word about the client has to be believed.
    private = "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7"
    assert f"--entrypoints.web.forwardedheaders.trustedips={private}" in command
    assert "--providers.plugin.localghostTailnetCA.domainsuffix=work" in command
    assert "--providers.plugin.localghostTailnetCA.mode=http" in command
    assert "--providers.plugin.localghostCA.mode=http" in command
    assert (
        "--experimental.localplugins.localghostFallback.modulename="
        "github.com/SmileyChris/traefik-localghost-fallback"
    ) in command
    assert all(
        mount["target"] != "/var/lib/localghost-tailnet-ca"
        for mount in model["services"]["traefik"].get("volumes", [])
    )


class StandInDocker(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """What the hub's plugins ask of Docker, with a count of how often."""

    daemon_threads = True

    def __init__(self, path: Path) -> None:
        self.projects: list[str] = []
        self.lists = 0
        self.followers: list[queue.Queue[str | None]] = []
        super().__init__(str(path), StandInDockerHandler)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def tell(self, event: str | None) -> None:
        """Announce an event, or end the streams of events for None."""
        followers = self.followers
        if event is None:
            self.followers = []
        for follower in followers:
            follower.put(event)

    def settled(self) -> int:
        """How often it was asked for a list, once that goes on for no longer."""
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            before = self.lists
            time.sleep(1)
            if self.lists == before:
                return before
        raise AssertionError("the hub asks Docker again and again")


class StandInDockerHandler(http.server.BaseHTTPRequestHandler):
    server: StandInDocker

    def do_GET(self) -> None:
        self.send_response(200)
        self.end_headers()
        if self.path.startswith("/containers/json"):
            self.server.lists += 1
            self.wfile.write(json.dumps(self.containers()).encode())
            return
        follower: queue.Queue[str | None] = queue.Queue()
        self.server.followers.append(follower)
        while event := follower.get():
            self.wfile.write(json.dumps({"Action": event}).encode() + b"\n")

    def containers(self) -> list[dict]:
        return [
            {
                "Id": name,
                "State": "running",
                "NetworkSettings": {"Networks": {"localghost": {}}},
                "Labels": {
                    "com.docker.compose.project": name,
                    f"traefik.http.routers.{name}.rule": f"Host(`{name}.localhost`)",
                    f"traefik.http.routers.{name}.service": name,
                    f"traefik.http.routers.{name}.entrypoints": "traefik",
                },
            }
            for name in self.server.projects
        ]

    def log_message(self, *_: object) -> None:
        pass


@contextmanager
def traefik_with_plugin(folder: Path) -> Iterator[Callable[[], set[str]]]:
    """Run Traefik with the certificate plugin, and yield what gives its routers."""
    plugin = "--providers.plugin.localghostTailnetCA"
    command = [
        "docker",
        "run",
        "--detach",
        "--security-opt=label=disable",
        "--publish=127.0.0.1::8080",
        f"--volume={PLUGINS}:/plugins-local:ro",
        f"--volume={folder}:/docker:ro",
        TRAEFIK_IMAGE,
        "--api.insecure=true",
        "--global.checknewversion=false",
        "--global.sendanonymoususage=false",
        "--providers.providersthrottleduration=100ms",
        "--experimental.abortonpluginfailure=true",
        "--experimental.localplugins.localghostTailnetCA.modulename="
        "github.com/SmileyChris/traefik-localghost-tailnet-ca",
        f"{plugin}.dockerendpoint=unix:///docker/docker.sock",
        f"{plugin}.network=localghost",
        f"{plugin}.pollinterval=400ms",
        f"{plugin}.domainsuffix=wrk",
        f"{plugin}.mode=http",
        f"{plugin}.registrypath=/docker/registry",
    ]
    started = subprocess.run(command, check=True, capture_output=True, text=True)
    container = started.stdout.strip()

    def routers() -> set[str]:
        published = subprocess.run(
            ["docker", "port", container, "8080/tcp"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        with urllib.request.urlopen(f"http://{published}/api/http/routers") as found:
            return {
                router["name"].partition("@")[0]
                for router in json.load(found)
                if "localghost" in router["provider"]
            }

    try:
        yield routers
    except BaseException:
        subprocess.run(["docker", "logs", container], check=False)
        raise
    finally:
        subprocess.run(
            ["docker", "rm", "--force", container], check=True, capture_output=True
        )


def eventually(check: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except OSError:
            pass  # Not listening yet.
        time.sleep(0.05)
    raise AssertionError(what)


def test_plugin_leaves_docker_alone_in_traefiks_interpreter() -> None:
    """Traefik interprets the plugins, which isn't quite what `go test` compiles.

    An idle hub used to ask Docker eight times a second what runs.
    """
    # Not tmp_path, whose name can be too long for a socket.
    with tempfile.TemporaryDirectory() as name:
        folder = Path(name)
        (folder / "registry").mkdir()
        docker = StandInDocker(folder / "docker.sock")
        with docker, traefik_with_plugin(folder) as routers:
            eventually(lambda: bool(docker.followers), "events aren't followed")
            before = docker.settled()

            docker.projects = ["demo"]
            docker.tell("start")
            eventually(lambda: routers() == {"demo"}, "the start wasn't noticed")
            assert docker.settled() > before

            docker.projects = []
            docker.tell(None)
            eventually(lambda: routers() == set(), "the restart wasn't noticed")
            before = docker.settled()

            (folder / "registry" / "shop.json").write_text("{}")
            eventually(lambda: docker.lists > before, "the registry wasn't noticed")
            docker.settled()


def hub_variants(registry: Path) -> Iterator[tuple[str, dict]]:
    """Each way the hub is put together, and what its Traefik then is."""
    variants = {
        "http": ("",),
        "https": ("", "_https"),
        "tailnet over http": ("", "_tailscale"),
        "tailnet over https": ("", "_https", "_tailscale", "_tailscale_https"),
    }
    for name, files in variants.items():
        model = compose_model(
            *(ROOT / "src/localghost" / f"proxy_compose{file}.yaml" for file in files),
            LOCALGHOST_GATEWAY_IMAGE="gateway:test",
            LOCALGHOST_REGISTRY_DIR=str(registry),
            LOCALGHOST_TAILSCALE_SUFFIX="tail1234",
        )
        yield name, model["services"]["traefik"]


def test_every_hub_variant_runs_the_stock_traefik(tmp_path) -> None:
    for name, traefik in hub_variants(tmp_path):
        assert traefik["image"] == TRAEFIK_IMAGE, name
        assert "build" not in traefik, name


def test_every_hub_variant_starts_with_the_computer(tmp_path) -> None:
    # That can be before someone's home folder is there, and Docker doesn't try again
    # when it finds no source for a mount that it may not make one for.
    for name, traefik in hub_variants(tmp_path):
        mounts = {
            mount["target"]: mount["bind"].get("create_host_path", True)
            for mount in traefik["volumes"]
            if mount["type"] == "bind"
        }
        assert mounts == {
            "/var/run/docker.sock": True,
            "/var/lib/localghost-registry": True,
        }, name


def test_every_hub_variant_keeps_up_with_what_starts_and_stops(tmp_path) -> None:
    # Compose replaces `command` outright, so an overlay has to repeat these.
    for name, traefik in hub_variants(tmp_path):
        command = traefik["command"]
        assert "--providers.providersthrottleduration=100ms" in command, name
        assert "--serverstransport.forwardingtimeouts.dialtimeout=3s" in command, name


def test_every_hub_variant_is_quick_to_start(tmp_path) -> None:
    # Docker would wait five seconds before it looks at a new hub at all.
    for name, traefik in hub_variants(tmp_path):
        health = traefik["healthcheck"]
        assert (health["start_interval"], health["start_period"]) == ("250ms", "30s"), (
            name
        )


def test_every_hub_variant_is_quick_to_stop(tmp_path) -> None:
    # A page that reloads by itself keeps a request open for as long as it is, and
    # Traefik would give it ten seconds to finish.
    for name, traefik in hub_variants(tmp_path):
        for entrypoint in {"web"} if name == "http" else {"web", "websecure"}:
            assert (
                f"--entrypoints.{entrypoint}.transport.lifecycle.gracetimeout=1s"
                in traefik["command"]
            ), name


def test_every_hub_variant_names_this_machine_as_loopback(tmp_path) -> None:
    for name, traefik in hub_variants(tmp_path):
        command = set(traefik["command"])
        entrypoints = {"web"} if name == "http" else {"web", "websecure"}
        assert (
            "--experimental.localplugins.localghostClient.modulename="
            "github.com/SmileyChris/traefik-localghost-client"
        ) in command, name
        for entrypoint in entrypoints:
            assert (
                f"--entrypoints.{entrypoint}.http.middlewares=localghost-client@docker"
                in command
            ), name
        # Defined once on the base file's labels; overlays only add labels.
        assert (
            traefik["labels"][
                "traefik.http.middlewares.localghost-client.plugin.localghostClient.routesPath"
            ]
            == "/proc/net/route"
        ), name
        # Only a tailnet hub has a gateway to ask who a tailnet address is.
        whois = traefik["labels"].get(
            "traefik.http.middlewares.localghost-client.plugin.localghostClient.whoisURL"
        )
        if "tailnet" in name:
            assert whois == "http://tailscale-gateway:41824/whois", name
        else:
            assert whois is None, name


def test_example_compose_exercises_consumer_contract() -> None:
    model = compose_model(
        ROOT / "examples" / "compose.yaml",
        COMPOSE_PROJECT_NAME="contract-fixture",
    )

    assert set(model["services"]) == {"web", "mailpit", "unlabelled"}
    assert model["networks"]["localghost"]["external"] is True

    web = model["services"]["web"]
    assert set(web["networks"]) == {"default", "localghost"}
    assert web["expose"] == ["8080"]
    assert web["labels"]["traefik.enable"] == "true"
    assert web["labels"][
        "traefik.http.services.contract-fixture-web.loadbalancer.server.port"
    ] == "80"
    assert web["labels"][
        "traefik.http.routers.contract-fixture-web.rule"
    ] == "Host(`contract-fixture.localhost`)"

    mailpit = model["services"]["mailpit"]
    assert mailpit["labels"][
        "traefik.http.routers.contract-fixture-mailpit.rule"
    ] == "Host(`mailpit.contract-fixture.localhost`)"
    assert "labels" not in model["services"]["unlabelled"]
