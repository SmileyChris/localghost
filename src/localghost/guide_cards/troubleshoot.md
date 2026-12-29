# localghost guide: troubleshoot

Start here:

```sh
{localghost} sessions list --running
{localghost} sessions logs NAME
{localghost} hub logs --tail 50
```

| Symptom | Cause and fix |
|---|---|
| Connection refused | The hub is stopped. `{localghost} hub up` |
| 404 "nothing is running at ..." | No route has that hostname. Compare it with `{localghost} status`. For Compose, see `{localghost} guide compose` |
| Any other 404 | It comes from the app |
| 502 | Normal for the first seconds. If it stays, the route exists but the app isn't answering: read its log. In Compose, check that it listens on 0.0.0.0 and that the port label is right |
| 504, or 502 after three seconds | Nothing took the connection in that time. Normal for a moment while the app stops. If it stays, the server is too busy: give one that handles a single request at a time more workers or threads |
| 503 "is offline" page | Normal for the first seconds after a start. If it stays, read the log. The app exited, or it is listening on another port; with native Docker on Linux the log says which after about ten seconds, and corrects itself if the app was only slow. Fix that, then `{localghost} restart NAME --detach`. In Compose, run `docker compose -p NAME ps`: a service whose healthcheck isn't passing has no route |
| 503 "is waiting" page | A forward has no server to route to. `session.route` in `{localghost} sessions list --json` says why |
| 400 or 403 from the app | The framework rejects the hostname; see below |
| "port ... is already in use" | Pass another `--port`; a custom command must take it through `{port}`. Or use `--isolate` on Linux with pasta. If it is this project's own server, use `forward`, with a new name if the project has been run before |
| "already running" | Reuse it, or `{localghost} restart NAME --detach` |
| "already served from" another directory | Another checkout has the name. Use `--name` |
| App on the wrong port | It ignored the port it was given. Use `{port}` in the command, or pass `"$@"` on in the wrapper script |
| "network localghost ... could not be found" | `{localghost} hub up`, then start the app again |

## Framework hosts

A framework may only accept host names listed in its development settings. `run`
sets `LOCALGHOST_HOSTS` to all the app's names, such as `NAME.localhost,NAME.wrk`
on a hub shared as `wrk`, for those settings to read. In Compose, a service only
gets it if its `environment:` lists `LOCALGHOST_HOSTS:`, with no value.

```sh
{localghost} guide docs integrating-applications django   # the settings to add
{localghost} guide docs tailscale vite      # Vite refuses only the tailnet name
{localghost} guide docs integrating-applications framework-configuration
```

In Django, if browsing works but forms return 403, `CSRF_TRUSTED_ORIGINS` is
missing. After a change, run `{localghost} restart NAME --detach`.

## Is it DNS or a proxy?

```sh
curl --noproxy '*' -H 'Host: NAME.localhost' http://127.0.0.1/
```

If that works and the URL doesn't, the problem is name resolution or an HTTP
proxy, or for https:// the certificate, not the route.

More: `{localghost} guide docs troubleshooting`
