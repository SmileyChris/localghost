# localghost guide: troubleshoot

Start here:

```sh
{localghost} status --json
{localghost} sessions logs NAME
{localghost} hub logs --tail 50
```

| Symptom | Cause and fix |
|---|---|
| Connection refused | The hub is stopped. `{localghost} hub up` |
| 404 page not found | No route has that hostname. Compare it with `routes` in the status. For Compose, see `{localghost} guide compose` |
| 502 | The route exists but the app isn't answering. Read its log. In Compose, check that it listens on 0.0.0.0 and that the port label is right |
| 503 "is offline" page | Normal for the first seconds after a start. If it stays, the app stopped: read its log, then `{localghost} restart NAME` |
| 503 "is waiting" page | A forward has nothing listening on its port. Start that server |
| 400 or 403 from the app | The framework rejects the hostname; see below |
| "port ... is already in use" | Pass another `--port`, or `--isolate` on Linux. If it is this project's own server, use `forward` |
| "already running" | Reuse it, or `{localghost} restart NAME` |
| "already served from" another directory | Another checkout has the name. Use `--name` |
| "not on port ... where the hub expects it" | The command ignored its port. Use `{port}`, or pass `"$@"` on in the wrapper script |
| "network localghost ... could not be found" | `{localghost} hub up`, then start the app again |

## Framework hosts

Allow the `.localhost` hostname in the app's development settings. For Django:

```python
ALLOWED_HOSTS = [".localhost"]
CSRF_TRUSTED_ORIGINS = ["http://*.localhost", "https://*.localhost"]
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
```

If browsing works but forms return 403, `CSRF_TRUSTED_ORIGINS` is missing.

## Is it DNS or a proxy?

```sh
curl --noproxy '*' -H 'Host: NAME.localhost' http://127.0.0.1/
```

If that works and the URL doesn't, the problem is name resolution or an HTTP
proxy, not localghost.

Full docs: https://smileychris.github.io/localghost/troubleshooting/
