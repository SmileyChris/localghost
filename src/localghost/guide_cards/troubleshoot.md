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
| 503 "is offline" page | Normal for the first seconds after a start. If it stays, read the log. The app exited, or it is listening on another port; with native Docker on Linux the log says which after about ten seconds, and corrects itself if the app was only slow. Fix that, then `{localghost} restart NAME --detach`. In Compose, run `docker compose -p NAME ps`: a service whose healthcheck isn't passing has no route |
| 503 "is waiting" page | A forward has no server to route to. `session.route` in `{localghost} sessions list --json` says why |
| 400 or 403 from the app | The framework rejects the hostname; see below |
| "port ... is already in use" | Pass another `--port`; a custom command must take it through `{port}`. Or use `--isolate` on Linux with pasta. If it is this project's own server, use `forward`, with a new name if the project has been run before |
| "already running" | Reuse it, or `{localghost} restart NAME --detach` |
| "already served from" another directory | Another checkout has the name. Use `--name` |
| App on the wrong port | It ignored the port it was given. Use `{port}` in the command, or pass `"$@"` on in the wrapper script |
| "network localghost ... could not be found" | `{localghost} hub up`, then start the app again |

## Framework hosts

Allow the `.localhost` hostname in the app's development settings. For Django:

```python
ALLOWED_HOSTS = [".localhost"]
CSRF_TRUSTED_ORIGINS = ["http://*.localhost", "https://*.localhost"]
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
```

Vite allows `.localhost`. If it refuses the tailnet name, run
`{localghost} restart NAME --detach`. In Compose, first add `__VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS:` to the
service's `environment:`, with no value.

If browsing works but forms return 403, `CSRF_TRUSTED_ORIGINS` is missing.

## Is it DNS or a proxy?

```sh
curl --noproxy '*' -H 'Host: NAME.localhost' http://127.0.0.1/
```

If that works and the URL doesn't, the problem is name resolution or an HTTP
proxy, or for https:// the certificate, not the route.

Full docs: https://smileychris.github.io/localghost/troubleshooting/
