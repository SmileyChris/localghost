# localghost guide

Localghost gives local apps http://NAME.localhost URLs through one shared hub.
The hub starts on demand.

## Start an app and check it

```sh
{localghost} run --detach       # from the app's directory; prints its Public URL
curl -sS -o /dev/null -w '%{http_code}\n' http://NAME.localhost
{localghost} sessions logs NAME
{localghost} restart NAME
{localghost} sessions stop NAME
```

## Which command

- Nothing is running yet: `{localghost} run --detach`
- `run` says Compose routing isn't saved: `{localghost} guide compose`
- The server is already running on a port: `{localghost} forward NAME PORT --detach`
- Keep the setup for next time: `{localghost} save --no-input`
- See what is running: `{localghost} status --json`

## Rules

1. Use `--detach`. Without it, `run` holds your shell and the app ends with it.
2. "Started" is not "ready". The URL returns 503 for the first seconds. Retry for
   up to 30 seconds, then read the logs.
3. Use the printed Public URL, not the host port, which can change between runs.
4. Check `status --json` before starting. If the app is already running, reuse it.
5. The hub is shared by every project on this machine. Don't run `hub down` or
   `sessions stop --all`, or stop a session you didn't start, unless asked.
6. Ask the user before `trust` or `tailscale` commands that change something.

## Topics

```sh
{topics}
```

Every command also has `--help`.

## Tell future agents

If the user wants it, add this to the project's AGENTS.md or CLAUDE.md:

```md
Run this app with `uvx localghost run --detach` instead of starting its server
directly. Read `uvx localghost guide` first.
```
