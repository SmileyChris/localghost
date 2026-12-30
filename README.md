# localghost

Localghost gives local servers friendly `.localhost` URLs instead of port
numbers:

- `https://storefront.localhost`
- `https://admin.storefront.localhost`
- `https://blog.localhost`

One loopback-only [Traefik](https://traefik.io/traefik/) hub routes every
development app by hostname, so nothing needs its own port.

```
          ▒█████████████▒
        ███▒           ▒███░
      ▓██░               ░███           ██                          ██
     ██▒                   ▒██          ██░                         ██░
    ▓█▒                     ░██         ██░ ░█████░  ▒█████  █████▓ ██░
   ░██    ███▓       ████    ▓█▒        ██░░██   ██░▒█▓     ██░ ░█▓ ██░
   ██░    ███▓       ▓███    ░██        ██░░██░  ██░▒██     ██▒ ░█▓ ██░
   ██░         █   █          ██        ██░ ░█████░  ░█████  █████▓ ██░
   ██░         ▒███▒          ██░
   ██                         ██░            ░▒▒                       ░
   ██                 ▓█████████▒            ░▒▒                      ▒▒
   ██              ▓██▒▒▒▒▒▒▒▒██▒    ░▒▒▒▒▒▒ ░▒▒▒▒▒▒░  ▒▒▒▒▒░ ░▒▒▒▒░ ▒▒▒▒▒
  ░██░          ░██▓▒▒▒▒▒▒▒▒▒▒▒██   ░▒▒   ▒▒ ░▒▒  ░▒░ ▒▒░  ░▒░ ░▒░    ▒▒
  ▒████▓     ▒███▒▒▒▒▒▒▒▒▒▒▒▒▒▒██   ░▒▒   ▒▒ ░▒▒  ░▒▒ ▒▒░  ░▒░    ░▒░ ▒▒░
  ██▒▒▒▒▓▓█▓▓▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒██░    ▒▒▒▒▒▒ ░▒▒  ░▒▒  ░▒▒▒▒░ ░▒▒▒▒░  ░▒▒▒
 ░██▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒▒██  ░▒   ░▒▒
 ░██▒▒▒▒███████▓▒▒▒▒███████▒▒▒▒▒██    ░▒▒▒
  ▒█████▓     ▒█████▓     ▒██████
```

## Quick start

You need Docker Engine 25+ or Docker Desktop, Docker Compose 5.x+,
[uv](https://docs.astral.sh/uv/getting-started/installation/), and
port 80 available. From an application directory, run:

```sh
uvx localghost run
```

Localghost detects Django, Vite, Astro, CakePHP, Laravel, plain PHP, static
HTML, and Docker Compose projects, starts the shared hub when needed, and
keeps the local URL visible while the application runs. Press Ctrl+C to stop
the application, or Ctrl+Z to detach and leave it running.

An unconfigured Compose project asks you to save its routing setup first:

```sh
uvx localghost save --run
```

Save a custom command the same way:

```sh
uvx localghost save --port 8080 --run -- ./server --port 8080
```

Use `save` when you want to persist setup without starting anything:

```sh
uvx localghost save
```

## Hub and background runs

The hub starts on demand, but you can manage it directly:

```sh
uvx localghost hub up      # start or reconcile the hub
uvx localghost status      # inspect hub state and routes
uvx localghost hub down    # remove it
```

Its dashboard is at [http://traefik.localhost](http://traefik.localhost).

Add `--detach` to `run` to keep an application going in the background, then
use `sessions`, `sessions logs NAME -f`, `sessions attach NAME`, `restart NAME`, and
`sessions stop NAME` to manage it. `sessions` shows every project and whether it
is responding. After you restart your machine, `sessions restore` brings back
everything that was running.

Already running the server yourself, from a debugger or another tool? Use
`localghost forward NAME PORT` to give its port a hostname:

```sh
npm run dev                      # you start the server (here on port 5173)
uvx localghost forward api 5173  # http://api.localhost now reaches it
```

Localghost routes to the port and never starts or stops the server; Ctrl+C
removes the route only. Add `--detach` to leave the forward in the background.

## Using localghost with AI agents

`localghost guide` prints a short offline guide written for coding agents: the
workflow, the rules, and a list of topics such as `localghost guide compose`.
`localghost guide docs` has the full documentation for the installed version.
Add this to a project's `AGENTS.md` or `CLAUDE.md` so agents use it:

```md
Run this app with `uvx localghost run --detach` instead of starting its server
directly. Read `uvx localghost guide` first.
```

## Documentation

Start at the [documentation home](docs/index.md), or jump straight in:

- [Run host applications](docs/running-host-apps.md): project types, ports,
  detached sessions, forwarding a running server, and `.localghost.toml`.
- [Save project setup](docs/saving-setup.md): what `save` writes and how to
  update it safely.
- [Integrate applications](docs/integrating-applications.md): the Compose
  contract, labels, and secondary services.
- [Host on a tailnet](docs/tailscale.md): the same URLs on your Tailscale
  devices via an opt-in gateway.
- [Operations](docs/operations.md), [Troubleshooting](docs/troubleshooting.md),
  [Security and trust](docs/security.md), and
  [Architecture](docs/architecture.md): running, fixing, and understanding the
  hub.
- [Development](docs/development.md): working on localghost itself.

Preview the docs locally with `uv run zensical serve` after installing the
development dependencies.
