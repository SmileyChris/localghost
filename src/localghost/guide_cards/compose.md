# localghost guide: compose

A Compose project needs routing labels once. `save` writes them to
`compose.override.yaml` and leaves the base file alone:

```sh
{localghost} save --dry-run --no-input                       # preview
{localghost} save --service web --port 8000 --no-input       # container port
{localghost} run --detach
```

Don't add `--run` to `save`; it holds your shell. Leave out `--service` and
`--port` to let localghost choose, and check its choice in the preview: it always
picks a service, even on a tie. If the project already has an override file,
`save` names the one to update:

```sh
{localghost} save --output docker-compose.override.yml --extend --no-input
```

## Manage it

- `sessions stop` and `restart` run `docker compose down`: the whole stack stops,
  databases included, and its logs go. Named volumes stay.
- If the image changed, run `docker compose -p NAME build` before `restart`.
- Always pass `-p NAME` when you use `docker compose` yourself, or you may get a
  second project with empty volumes. `up` needs the hub: `{localghost} hub up`.
- A stack started that way is in `{localghost} status`, not in `sessions list`.

## Rules

- NAME is `name` in `.localghost.toml`, then `COMPOSE_PROJECT_NAME`
  (environment or `.env`), then `name:` in the Compose file, then the folder name.
  A project whose volumes are under its folder name keeps that; `run` says so.
  `run --name` overrides it; `save --name` is refused. If the folder name has a `_`, set `COMPOSE_PROJECT_NAME` in `.env`.
- If `run` can't tell which project holds the data, or another checkout uses the
  `name:`, it stops and asks for `--name`. The wrong one starts with empty volumes
  or takes over the other's, so ask the user unless it is clear.
- `run` refuses `--port` and `--isolate` here. Don't add a `--` command: it runs on
  the host instead of Compose.
- The app must listen on 0.0.0.0 inside its container, not 127.0.0.1.
- The port label is the container port. A service reached only through the hub
  needs no `ports:`.
- Never add the hub to the project's Compose files. The `localghost` network
  stays `external: true`.

## A second web service

`save` routes one service. To serve another at http://mail.NAME.localhost, add it
by hand under `services:` in the override file, using its name from the base file:

```yaml
  mail:
    networks: [default, localghost]
    labels:
      - "traefik.enable=true"
      - "traefik.docker.network=localghost"
      - "traefik.http.routers.${COMPOSE_PROJECT_NAME}-mail.entrypoints=web"
      - "traefik.http.routers.${COMPOSE_PROJECT_NAME}-mail.rule=Host(`mail.${COMPOSE_PROJECT_NAME}.localhost`)"
      - "traefik.http.routers.${COMPOSE_PROJECT_NAME}-mail.service=${COMPOSE_PROJECT_NAME}-mail"
      - "traefik.http.routers.${COMPOSE_PROJECT_NAME}-mail-secure.entrypoints=websecure"
      - "traefik.http.routers.${COMPOSE_PROJECT_NAME}-mail-secure.rule=Host(`mail.${COMPOSE_PROJECT_NAME}.localhost`)"
      - "traefik.http.routers.${COMPOSE_PROJECT_NAME}-mail-secure.service=${COMPOSE_PROJECT_NAME}-mail"
      - "traefik.http.routers.${COMPOSE_PROJECT_NAME}-mail-secure.tls=true"
      - "traefik.http.services.${COMPOSE_PROJECT_NAME}-mail.loadbalancer.server.port=8025"
```

The `-secure` router serves https:// once the user has set up trust. `run` prints
only the main URL, so tell the user this one yourself.
