# localghost guide: compose

A Compose project needs routing labels once. `save` writes them to
`compose.override.yaml` and leaves the base file alone:

```sh
{localghost} save --dry-run --no-input                       # preview
{localghost} save --service web --port 8000 --no-input       # container port
{localghost} run --detach
```

Leave out `--service` and `--port` to let localghost choose. If the project
already has an override file, `save` names the one to update:

```sh
{localghost} save --output docker-compose.override.yml --extend --no-input
```

`run` calls `docker compose up`. Running `docker compose up` yourself also
works once the hub is up: `{localghost} hub up`.

## Rules

- NAME is the Compose project name. Change it with `COMPOSE_PROJECT_NAME`
  in `.env`; `--name` is refused.
- `run` refuses `--port`, `--isolate` and a `--` command here.
- The app must listen on 0.0.0.0 inside its container, not 127.0.0.1.
- The port label is the container port. A service reached only through the hub
  needs no `ports:`.
- Never add the hub to the project's Compose files. The `localghost` network
  stays `external: true`.

## A second web service

Serve it at http://mail.NAME.localhost by adding this to the service in the
override file:

```yaml
    networks: [default, localghost]
    labels:
      - "traefik.enable=true"
      - "traefik.docker.network=localghost"
      - "traefik.http.routers.${COMPOSE_PROJECT_NAME}-mail.entrypoints=web"
      - "traefik.http.routers.${COMPOSE_PROJECT_NAME}-mail.rule=Host(`mail.${COMPOSE_PROJECT_NAME}.localhost`)"
      - "traefik.http.routers.${COMPOSE_PROJECT_NAME}-mail.service=${COMPOSE_PROJECT_NAME}-mail"
      - "traefik.http.services.${COMPOSE_PROJECT_NAME}-mail.loadbalancer.server.port=8025"
```

For HTTPS too, copy the `-secure` router labels `save` wrote for the main
service.
