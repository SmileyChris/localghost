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
- On Linux the route stays with the first server's directory, so another project
  that takes the port is not served under this name. If the owner can't be read,
  as with `docker run -p`, the route follows the port.
- To change the port, stop the forward and create it again.
- A name that a remembered project uses is refused, even this project's own from
  an earlier `run`. Choose another name.
- `save` doesn't apply. localghost remembers the name and port itself.
- Ports localghost already routes are refused, including those of its own runs.

Check the route's state in `session.route`. It starts with `up`, `waiting:` or
`failing:`, and gives the reason.

```sh
{localghost} sessions list --running --json
```
