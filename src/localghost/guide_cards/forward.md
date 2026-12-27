# localghost guide: forward

Use `forward` when something else owns the server: the user's terminal, a
debugger, an IDE or `docker run`. It only routes to the port. It never starts
or stops the server.

```sh
{localghost} forward api 5173 --detach   # http://api.localhost -> port 5173
{localghost} forward api --detach        # reuse the remembered port
{localghost} sessions logs api
{localghost} sessions stop api           # removes the route only
```

- The server may start later. The route comes up when something listens on the
  port, and returns by itself after the server restarts.
- On Linux the route stays with the first server's directory. If another
  project takes the port, it is not served under this name.
- To change the port, stop the forward and create it again.
- A name that a remembered project uses is refused. Choose another name.
- Ports localghost already routes are refused, including those of its own runs.

Check the route's state in `session.route`: `up`, `waiting: ...` or
`failing: ...`.

```sh
{localghost} sessions list --running --json
```
