# localghost guide: run

```sh
{localghost} run --dry-run              # show the plan, start nothing
{localghost} run --detach               # start in the background
{localghost} run --detach -C path/to/app
```

Detects Django, Vite, Astro, CakePHP, Laravel, plain PHP, static HTML and Docker
Compose. If it finds more than one, choose with `--type`. `run` never writes
project files.

## Name

NAME is `--name`, then `name` in `.localghost.toml`, then `COMPOSE_PROJECT_NAME`
(environment or `.env`), then the project folder's name. A generic folder such as
`web` or `frontend` inside a repository uses its parent's name. A name can't
contain `_`. If another checkout already serves the name, start this one with a
different `--name`; don't stop the other.

## Any other command

Put it after `--`, with `{port}` where it takes its port. It needs `--port` or
`--type`. A server that listens only on 127.0.0.1 is normally fine:

```sh
{localghost} run --detach --port 8000 -- just dev {port}
{localghost} run --detach --port 8000 -- make dev PORT={port}
{localghost} run --detach --type vite -- just dev {port}   # Vite's port, 5173
```

The script must hand the port to its server. For recipes, and scripts that read
`PORT`: `{localghost} guide docs running-host-apps scripts-just-and-make`

A plain `run` doesn't remember the command next time; `{localghost} guide save`
makes it stick.

With `{port}`, a busy port moves to the next free one. Without it, the command
must already listen on `--port`, and a busy port is an error.

A `dev` script that wraps another script must pass its arguments on (`"$@"`),
or the server starts on the wrong port. The URL stays 503. With native
Docker on Linux the log says so after about ten seconds.

## If the app checks host names

`run` sets `LOCALGHOST_HOSTS` to the names it serves the app at, separated by
commas, for its settings to read. How to use it, with Django's settings:
`{localghost} guide docs integrating-applications framework-configuration`

## Several servers that need fixed ports

On Linux with pasta installed, `--isolate` gives the run its own network, so each
server keeps its usual port. Without pasta it warns and runs normally:

```sh
{localghost} run --detach --isolate
```

Host services such as a local database are then not on 127.0.0.1, and only the
`--port` port is reachable from outside.

## Manage it

```sh
{localghost} sessions list --running     # --json for details
{localghost} sessions logs NAME         # -f never returns by itself
{localghost} restart NAME --detach      # after changing config or dependencies
{localghost} sessions stop NAME         # both take several names
```

- `sessions list` says `responding`, `starting` or `not responding` for each app.
- If localghost says apps were running before this machine restarted, tell the
  user. `{localghost} sessions restore` starts them all, so run it only if asked.
- Host logs keep earlier runs, so read the end. `sessions stop` ends access to
  them, so read them first.
- `sessions stop` keeps the project, so `restart` can start it again;
  `sessions forget` drops it. `restart` reads `.localghost.toml` again,
  including `command`. The name, and any options or command given to `run` itself,
  are remembered and win. To change those, stop it and use `run`.
- If `restart` says the app runs in someone's terminal, ask before stopping it.
- For Compose, see `{localghost} guide compose` first.
