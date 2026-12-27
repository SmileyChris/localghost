# localghost guide

Localghost gives local apps http://NAME.localhost URLs through one shared hub,
and https:// ones if the user has set up trust. The hub starts on demand.

## Start an app and check it

```sh
{localghost} sessions list --running   # already up, from this directory?
{localghost} run --detach              # in the app's directory; prints its URL
curl -sS -o /dev/null -w '%{http_code}\n' http://NAME.localhost
{localghost} sessions logs NAME
{localghost} restart NAME --detach  # rereads the config
{localghost} sessions stop NAME
```

## Which command

- A detected app (Django, Vite, PHP, static...): `{localghost} run --detach`
- Any other command: `{localghost} run --detach --port 8000 -- ./server {port}`.
  Give `--port`; a busy one moves to the next free
- `run` says no Compose service is configured to route: `{localghost} guide compose`
- A server already running on a port: `{localghost} forward NAME PORT --detach`
- Save options so a plain `run` is enough next time: `{localghost} guide save`

## Rules

1. Use `--detach` with `run`, `restart` and `forward`. Without it they can hold
   your shell, and the app ends with it. `save --run` always does.
2. "Started" is not "ready". The URL returns 503 or 502 for the first seconds.
   Retry for up to 30 seconds, then read the logs.
3. Use the printed Public URL, not the host port, which can change between runs.
   It is https:// once trust is set up; http:// works too.
4. If the app is already running from this directory, reuse it. If its name is
   running from another one, start yours with a different `--name`.
5. The hub is shared by every project on this machine. Unless asked, don't run
   `hub down` or `sessions stop --all`, or stop a session you didn't start.
6. If `run` prints a Tailnet URL, the user shares this hub, so their tailnet
   devices can open the app too. Tell the user. Ask before running `trust` or
   `tailscale` commands that change something.

"Starting hub" and "Removing route for ..." are routine and disturb nothing.

## Topics

```sh
{topics}
```

Every command also has `--help`.

## Tell future agents

If the user wants it, add this to the project's AGENTS.md or CLAUDE.md. If the
app needed options, save them first, or a plain `run` won't work:

```md
Run this app with `uvx localghost run --detach` instead of starting its server
directly. Read `uvx localghost guide` first.
```
