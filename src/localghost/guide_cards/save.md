# localghost guide: save

`save` writes the setup so that later a plain `run` is enough. It starts
nothing unless you add `--run`, which holds your shell. Save, then run:

```sh
{localghost} save --dry-run --no-input   # preview
{localghost} save --no-input
{localghost} run --detach
```

Host apps and custom commands are saved to `.localghost.toml`:

```sh
{localghost} save --no-input --name shop
{localghost} save --no-input --port 8000 -- just dev {port}
```

```toml
[run]
name = "shop"
port = 8000
command = ["just", "dev", "{port}"]
```

Keys: `type`, `name`, `root`, `port`, `command`, `isolate`. All are optional,
but `command` needs `port` or `type`. An unknown key is an error.

- An existing file is not changed without `--extend`, which keeps a `.bak` copy.
- `--local` saves personal settings to the uncommitted `.localghost.local.toml`:
  `{localghost} save --local --port 8401`
- Command-line options win over the files, and the files win over detection.

Compose projects are saved differently: `{localghost} guide compose`. A lone
Dockerfile needs its container port, and gets a new `compose.yaml`:

```sh
{localghost} save --type dockerfile --port 8080 --no-input
```
