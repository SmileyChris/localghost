# localghost guide: save

`save` writes the setup so that later a plain `run` is enough. A detected app
that needs no options doesn't need saving. `save` starts nothing unless you add
`--run`, which holds your shell. Save, then run:

```sh
{localghost} save --dry-run --no-input   # preview
{localghost} save --no-input
{localghost} run --detach
```

Host apps and custom commands are saved to `.localghost.toml`. For example, one of:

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

Keys: `type`, `name`, `root`, `port`, `command`, `isolate`, `tailnet`. All are
optional, but `command` needs `port` or `type`. An unknown key is an error. Write
`tailnet = false` by hand to keep the app off the user's tailnet when the hub is
shared; `restart` applies it.

- The port is saved too. A saved port that is busy makes `run` fail, except for a
  command with `{port}`, which moves to the next free one. If a detected
  app's default port was busy when you saved, the file holds the port it moved to;
  check it.
- An existing file is not changed without `--extend`, which keeps a `.bak` copy.
  Comments inside `[run]` are lost.
- `--local` saves personal settings to the uncommitted `.localghost.local.toml`:
  `{localghost} save --local --port 8401`. It updates that file in place,
  and may add it to `.gitignore`.
- Command-line options win over the files, and the files win over detection.

Compose projects are saved differently: `{localghost} guide compose`. A lone
Dockerfile needs its container port, and gets a new `compose.yaml`:

```sh
{localghost} save --type dockerfile --port 8080 --no-input
```
