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
`--name`; don't stop the other.

## Any other command

Put it after `--`, with `{port}` where it takes its port:

```sh
{localghost} run --detach --port 8000 -- just dev {port}
{localghost} run --detach --type vite -- just dev {port}   # Vite's port, 5173
```

With `{port}`, a busy port moves to the next free one. Without it, the command
must already listen on `--port`, and a busy port is an error.

A `dev` script that wraps another script must pass its arguments on (`"$@"`),
or the server starts on the wrong port.

## Several servers that need fixed ports

On Linux with pasta installed, `--isolate` gives the run its own network, so
each server keeps its usual port:

```sh
{localghost} run --detach --isolate
```

Host services such as a local database are then not on 127.0.0.1.

## Manage it

```sh
{localghost} sessions list --running --json
{localghost} sessions logs NAME         # add -f only if you can interrupt it
{localghost} restart NAME               # after changing config or dependencies
{localghost} sessions stop NAME
```
