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

NAME is the project folder's name. A generic folder such as `web` or `frontend`
inside a repository uses its parent's name. Override it with `--name`. If
another checkout already serves the name, start this one with a different
`--name`; don't stop the other. A name can't contain `_`.

## Any other command

Put it after `--`, with `{port}` where it takes its port:

```sh
{localghost} run --detach --port 8000 -- just dev {port}
{localghost} run --detach --type vite -- just dev {port}   # Vite's port, 5173
```

A plain `run` doesn't remember the command next time; `{localghost} guide save`
makes it stick.

With `{port}`, a busy port moves to the next free one. Without it, the command
must already listen on `--port`, and a busy port is an error.

A `dev` script that wraps another script must pass its arguments on (`"$@"`),
or the server starts on the wrong port. The URL stays
503, and on Linux the log says so after about ten seconds.

## Several servers that need fixed ports

On Linux with pasta installed, `--isolate` gives the run its own network, so
each server keeps its usual port:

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
{localghost} sessions stop NAME
```

Logs keep earlier runs, so read the end. `restart` reuses the options the app was
started with, reads `.localghost.toml` again, and also starts a stopped app. For
Compose, run `docker compose build` first if the image changed.
