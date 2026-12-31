# Developing local<span class="brand-accent">ghost</span>

This page is for working on localghost itself: the repository layout, the
checks to run before a change, and how releases are cut. Using localghost
needs none of it; start at the [home page](index.md) instead.

## Repository layout

- `compose.yaml` is the stable public interface and must remain self-contained.
- `examples/compose.yaml` supplies primary, secondary, and unlabelled fixtures.
- `scripts/integration-test.sh` exercises the compatibility contract.
- `src/localghost/` contains the packaged Click CLI, bundled hub Compose
  definition, override generator, source-loaded Traefik plugins, and the sources of
  the tailnet gateway.
- `pyproject.toml` and `uv.lock` define the build and locked development
  environment.
- `.github/workflows/ci.yml` validates the project on Linux with Docker Compose
  5.1.4, which is the fixed CI baseline rather than a required user-side patch
  version.
- `.github/dependabot.yml` proposes reviewed Python, Traefik, and GitHub Actions
  updates. For Traefik it changes only `compose.yaml`; the contract tests fail until
  the packaged Compose files name the same version. The pinned Caddy host-bridge
  image lives in `generator.py`, and the tailnet gateway pins Go and its modules in
  `tailscale_gateway/`, so review those explicitly during dependency maintenance.

- `src/localghost/guide_cards/` holds the text of `localghost guide`, written for
  AI agents. Update the matching card when behavior changes. Tests check that
  the commands and options in the cards exist and that each card stays short,
  but not that the prose is right. See [Fact-checking the agent guide](#fact-checking-the-agent-guide).
- `src/localghost/docs/` holds a link to each page in `docs/` that `localghost
  guide docs` offers, and a build packages the pages themselves. For a new page,
  add a link there and its name to `PAGES` in `guide.py`; a test fails until both
  are done. The cards point to sections by name, so a test also fails if a
  heading they use changes.

The hub Compose file must not gain application-specific mounts, state, or
configuration files. Consumers rely on the fixed `localghost` project and
`localghost` network names.

## Static validation

Resolve and validate both Compose files:

```sh
docker compose -f compose.yaml config --quiet
COMPOSE_PROJECT_NAME=localghost-fixture-a \
  docker compose -f examples/compose.yaml config --quiet
bash -n scripts/integration-test.sh
uv run ruff check .
uv run pytest
(cd src/localghost/traefik_plugin/src/github.com/SmileyChris/traefik-localghost-ca \
  && go test ./...)
(cd src/localghost/tailscale_gateway && GOTOOLCHAIN=go1.26.3 go test ./...)
```

The pytest suite covers generator logic in isolation and exercises the CLI
against resolved Compose models. It validates generated Compose, Dockerfile,
host-bridge, extension, backup, and refusal behavior.

Every command waits for what it imports. So modules that take long to load, such as
`rich` and `asyncio`, are imported in the functions that use them, and
`tests/test_startup.py` lists them. A process that goes on for days imports what it may
need as soon as its application runs, because an upgrade can remove it after that.

Traefik interprets its plugins, and what it makes of them can differ from what
`go test` compiled. So `tests/test_compose_contract.py` also runs the certificate
provider and the bootstrap in the real Traefik. `hub up` notices when a bundled
plugin changed, and replaces the hub.

Review the fully rendered fixture configuration when changing interpolated
labels:

```sh
COMPOSE_PROJECT_NAME=localghost-fixture-a \
  docker compose -f examples/compose.yaml config
```

## Integration suite

Run:

```sh
./scripts/integration-test.sh
```

The suite is destructive only to Docker resources named `localghost`,
`localghost-fixture-a`, `localghost-fixture-b`, `localghost-fixture-host`, and
`localghost-fixture-dockerfile`. It refuses to begin if any of those resources
already exist and cleans up resources it creates even after failure. Ports 80,
18080, 18443, and 19090 must be available.

**It also destroys the CA volumes.** Teardown runs with `--volumes`, and the
volumes holding the bootstrapped root are named `localghost` like everything
else. On a machine with trusted HTTPS configured that leaves the hub unable to
start — it crash-loops on a missing bootstrapped root — until
`localghost trust install` runs again. The suite therefore refuses to begin in
that state. Either point
`LOCALGHOST_STATE_DIR` at a scratch directory, which leaves your own trust
configuration untouched, or set `LOCALGHOST_ACCEPT_CA_RESET=1` to accept the
reset and re-bootstrap afterwards.

Coverage includes:

- validation and hub-first external-network failure;
- repeated idempotent hub startup and container health;
- exact loopback port publication and absence of raw API port publication;
- two concurrent fixture projects with isolated primary routes;
- secondary-service routing and rejection of an unlabelled container;
- explicit backend-port selection when another port is exposed;
- generated bridging to an HTTP application running directly on the host;
- trusted HTTPS routing with the bootstrapped public root, without changing the
  host trust store;
- dashboard root redirection and internal dashboard access;
- removal of one application without affecting another or the hub;
- hub restart and forced reconciliation without consumer recreation; and
- recreation on a non-default loopback port.

Override test names or ports only when necessary:

```sh
TEST_DEFAULT_PORT=18081 \
TEST_ALTERNATE_PORT=18082 \
TEST_HTTPS_PORT=18444 \
./scripts/integration-test.sh
```

`LOCALGHOST_STATE_DIR` and `LOCALGHOST_ACCEPT_CA_RESET` control the trust
guard described above.

CI should retain the default port-80 run because loopback publication on the
public default is part of the release contract.

## The tailnet gateway's image

The gateway is the one part of the hub that is compiled. CI publishes its image on
GitHub's registry, so users don't have to build it. The image's tag is a fingerprint of
the gateway's sources, and this prints the whole name:

```sh
python src/localghost/gateway_image.py
```

On `main` and on release tags, CI publishes the image of that name unless there is one.
It then downloads and starts it without signing in, on x86-64 and on ARM64, and only
after that does a release go to PyPI.

- Until a change to the gateway has been through CI on `main`, everyone who runs it
  builds the image.
- Released versions go on downloading theirs, so don't delete any from the registry.
- When CI is denied the download, the image is private. Its settings are among the
  repository's packages on GitHub.

## Fact-checking the agent guide

Agents act on `localghost guide` without checking it, so a wrong sentence there
does more harm than one in these docs. When the cards or the behavior they
describe have changed since the last release, give this prompt to a coding agent
that didn't write the change, from the root of this repository:

```text
Fact-check the text of the `localghost guide` command. The cards are
src/localghost/guide_cards/*.md, rendered by src/localghost/guide.py. They tell
AI agents how to use the localghost CLI, so a false or misleading sentence makes
agents do the wrong thing.

Go through every factual claim in every card, including table rows, comments
beside commands, quoted error messages, default behavior, and what a command
does with no terminal attached. Check each against the implementation in
src/localghost. The code is the authority; docs/ may itself be out of date. Try
to refute claims rather than confirm them. Look hardest at claims that fail in
some ordinary case an agent would meet, at differences between host, Compose
and forward projects, and at advice that contradicts another card.

Do not edit this repository. Run localghost with
`uv run --frozen --no-sync localghost ...`. Commands that only read, such as
`--help`, `guide`, `status --json` and `run --dry-run`, are fine. To try anything
more, use scratch projects in a temporary directory, with LOCALGHOST_STATE_DIR
pointing at another one and a stub `docker` first on PATH that passes on
read-only commands and refuses the rest. The hub may be in use, so do not start,
stop, restart or forget any existing project, and do not run `hub`, `trust` or
`tailscale` commands that change anything. Settle what you can't try this way by
reading, and say so.

Report only problems, most harmful first. For each, give the card and exact
sentence, what is actually true with file:line evidence, whether you ran it or
only read it, and a corrected sentence. Where the card describes what the
command should do, call it a likely code bug instead. Then list behavior the cards omit that
would change what an agent does. Finish with roughly how many claims you
checked. If a card is right, say so in one line.
```

Reproduce a reported problem before changing a card. A finding can also mean that
the behavior is wrong rather than the text.

## Documentation

Documentation is built with [Zensical](https://zensical.org/). Preview it
locally with:

```sh
uv run zensical serve
```

Build the static site with:

```sh
uv run --frozen zensical build
```

## Build the CLI package

Build both the source distribution and wheel:

```sh
uv build --no-sources
```

Test the local package through the same isolated tool mechanism used after PyPI
publication:

```sh
uvx --from . localghost --help
uvx --from . localghost hub down --help
uvx --from . localghost save --help
uvx --from . localghost run --help
```

## Release-candidate test

The checked-in source test does not prove that the packaged CLI contains the
hub definition it starts. Before release, build a candidate wheel, then run
the lifecycle commands from that wheel:

```sh
uv build --no-sources
wheel=$(find dist -maxdepth 1 -name '*.whl' -print -quit)
uvx --isolated --from "$wheel" localghost hub up
uvx --isolated --from "$wheel" localghost hub down
```

CI performs the same wheel smoke test before the source integration suite.

## PyPI authentication

For releases from GitHub Actions, use PyPI Trusted Publishing (recommended).
After configuring the repository, workflow, and environment in PyPI, `uv
publish --trusted-publishing always` obtains a short-lived credential through
GitHub Actions OIDC; no long-lived PyPI token is stored in GitHub.

For a manual publish, provide a project-scoped PyPI API token to `uv`:

```sh
UV_PUBLISH_TOKEN=pypi-xxxxxxxx uv publish
```

`uv auth login https://upload.pypi.org/legacy/` is an alternative for storing
the token in uv's credential store. Do not commit tokens or credentials. PyPI
does not support account username-and-password uploads; use an API token.

## Release checklist

1. Review dependency changes and security implications, including the Traefik
   hub image, the generated Caddy host-bridge image, and the tailnet gateway's.
2. Run static validation and the local integration suite. If the agent guide or
   the behavior it describes changed, [fact-check it](#fact-checking-the-agent-guide).
3. Pilot two independent checkouts with unique Compose project names (e.g. two
   checkouts of the same application).
4. Update `CHANGELOG.md` and `pyproject.toml` version, and all example version
   tags.
5. Make a trial build with `uv build --no-sources`, test the resulting wheel
   with `uvx`, and exercise the lifecycle commands from the release commit in
   CI. Push that exact commit to `main`, then wait for its CI run to succeed.
   When documentation changed, also wait for the GitHub Pages deployment to
   succeed:
   ```sh
   gh run list --commit "$(git rev-parse HEAD)"
   gh run watch <run-id>
   ```
6. After those workflows pass, use a clean checkout of that exact commit to
   build artifacts for the GitHub release, smoke-test the wheel, and record
   both checksums. PyPI receives the workflow's own build rather than these,
   so treat the checksums as a record of what was attached to the release:
   ```sh
   test -z "$(git status --porcelain)"
   rm -rf dist
   uv build --no-sources
   wheel=$(find dist -maxdepth 1 -name '*.whl' -print -quit)
   sdist=$(find dist -maxdepth 1 -name '*.tar.gz' -print -quit)
   test -n "$wheel" && test -n "$sdist"
   uvx --isolated --from "$wheel" localghost hub up
   uvx --isolated --from "$wheel" localghost hub down
   sha256sum "$wheel" "$sdist"
   ```
7. Create the immutable SemVer tag and a draft GitHub release for that commit,
   attaching the exact artifacts from step 6. Patch-release notes should be short and
   front-facing: one summary sentence, 3–6 practical highlights, and an
   `uvx --refresh localghost` upgrade command. Reserve a full introduction and
   CLI reference for major releases.
   ```sh
   git tag -a v<version> -m "v<version>"
   git push origin v<version>
   gh release create v<version> "$wheel" "$sdist" \
     --draft --title "localghost v<version>" --notes-file <release-notes.md>
   ```
8. Pushing the tag publishes to PyPI: the `publish` job in `ci.yml` runs on
   any `v*` tag once the integration job passes and the gateway's image can be
   downloaded, builds on a clean checkout, and uploads through Trusted Publishing
   from the `pypi` environment. Watch that run rather than uploading by hand, and
   note that it rebuilds, so the files on PyPI are not byte-identical to step 6's:
   ```sh
   gh run list --commit "$(git rev-parse v<version>)"
   gh run watch <run-id>
   ```
   Publish by hand only if that workflow is unavailable:
   ```sh
   uv publish "$wheel" "$sdist"
   ```
9. Wait for the published version to resolve from PyPI, then refresh and verify
   its lifecycle. Confirm a refreshed unpinned resolution selects the same
   version:
   ```sh
   uvx --refresh localghost@<version> --version
   uvx --refresh localghost@<version> hub up
   uvx localghost@<version> hub down
   uvx --refresh localghost --version
   ```
   PyPI propagation can take a short time; retry the exact-version check until
   it resolves rather than assuming an upload is immediately available.
10. Publish the GitHub release draft only after the PyPI verification succeeds:
    ```sh
    gh release edit v<version> --draft=false
    ```

Consumer-visible changes to fixed names, labels, hostname conventions, or
lifecycle commands require a major version. Additive compatible features may be
minor releases; compatible fixes, reviewed image updates, and documentation
updates may be patch releases.
