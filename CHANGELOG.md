# Changelog

All notable changes to this project will be documented in this file. The project
uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Changed

- The hub takes in right away what starts and stops. It did so every two seconds at
  most, so a small application now answers about a second sooner after `run`, and
  two seconds sooner after `restart`.
- The hub gives up on connecting to a container after 3 seconds, not 30. That is how
  long a request could hang that was sent while the container was being stopped. A
  server that is too busy to accept a connection in that time gets a 504 for it, as
  one on the host already got a 502.
- Stopping an application takes under a second. When its page had just been loaded,
  removing its route took five seconds more.
- `run` and `restart` are about a second quicker. Of that, half was spent waiting for
  a hub that was running already. The rest is that a route is there a tenth of a
  second after its application listens, for one that takes up to two minutes to start.
  That could take a second, and ten once it had been starting for half a minute.
- Every command starts in half the time, a tenth of a second sooner. That counts
  twice for `run` in a terminal, which starts a background process, too.
- `status` and `sessions list` ask Docker about all Compose projects at once, not
  several times about each. With five of them running, both take a third of the time.
- The hub starts in one or two seconds, where it took five or six, and is away for
  about as long when an upgrade replaces it. This needs Docker Engine 25, as `run` has
  since 4.8.0.
- Stopping or replacing the hub no longer takes ten seconds more while a page is open
  that reloads by itself, or while anything else is still being answered. It waits a
  second for that, or two for a hub of an earlier version.
- An idle hub leaves Docker alone. With trusted HTTPS on, it asked four times a second
  what runs, and eight times with tailnet hosting. That kept Docker and the hub busy
  with 8% to 40% of a processor core. Now Docker tells the hub of each change.
- The hub is the official Traefik image, with localghost's plugins put into its
  container. Nothing is built for it any longer. The first `hub up` on a machine takes
  6 seconds, where it took 25, and leaves no Go toolchain in Docker's build cache,
  which was 755 MB.
- Tailnet hosting downloads the image of its gateway, 9 MB from GitHub's registry. Each
  machine built it, which took a minute or more, downloaded 150 MB, and left 1.3 GB in
  the build cache. That still happens if the download fails, or for a processor other
  than x86-64 and ARM64. `hub up --rebuild` builds it in any case.
- An upgrade replaces the hub, and its tailnet gateway, only if something in it changed.
  The images of earlier versions are no longer used; `docker image ls 'localghost-t*'`
  lists them.
- localghost needs `ruamel.yaml` 0.18.15 or newer, for what `save --extend` now
  keeps of a file.

### Fixed

- Sharing on a public suffix such as `dev` works on a machine where
  `localghost trust` hasn't been run. `hub up`, `hub down` and `tailscale share`
  failed there with "unknown flag: --file", so nothing was shared and the hub
  couldn't be started or stopped.
- `tailscale share` fails, and puts the tailnet's DNS back, when Docker couldn't
  make the gateway and the hub was already running. It reported success, with
  tailnet names pointing at nothing. `run` and `hub up` show Docker's error then
  too, where they said that the gateway keeps retrying.
- Resizing the terminal during a run no longer freezes or crashes it, which was
  most likely when dragging the window's edge while the application was printing.
- Detaching from an application as it prints, or closing its terminal, leaves it
  running. It could be stopped instead, though localghost said that it was still
  running: about every other time for one that prints without a pause.
- A terminal that falls too far behind an application's output, because it was
  paused or its connection stalled, is told that this is why it was detached. It
  got the same answer as Ctrl+Z does, with no reason.
- When a run ends while its terminal is too far behind to be told how, or its
  background process is killed, localghost says that it has ended and exits 1.
  It said that the application was still running, and exited 0.
- A terminal that was paused as its run ended, or that can't keep up with it,
  still shows up to 2 MB of output and how the run ended. localghost could leave
  out the end, say that the application was still running, and exit 0, and always
  did so after Ctrl+Z, another key or a resize. Ctrl+Z did that in any terminal
  while the route of an application that had ended was being removed.
- `sessions stop` waits until the hub has dropped the route, usually a tenth of a
  second. A request right after it could hang for 10 seconds or more, then get a
  502 or a 504.
- `run` works in a folder with braces in its path, where it ended in a traceback
  for a Django project with a virtualenv, and in one with `${`, where Docker
  refused to start the bridge.
- `tailscale share` and `unshare` say so when the Tailscale API hangs up part way.
  They ended in a traceback, which could leave the hub half shared.
- Ctrl+C during `tailscale share` puts the tailnet's DNS back, as a failure does,
  and says how to start the hub again. The DNS was left pointing at this machine
  for the whole tailnet, and the hub half started.
- When a share fails and the tailnet's DNS can't be put back either, localghost
  keeps the record of what it was, for `tailscale unshare` to restore later. It
  said that the DNS was not restored, and threw the record away.
- Every command explains a broken `tailscale.json` and what to do about it.
  `trust install`, `trust status`, `tailscale share` and `tailscale trust` ended
  in a traceback, the first of them after it had installed the root.
- Names, paths and messages are printed as they are when output goes to a file or
  a pipe. Text in square brackets was left out, `:smile:` became an emoji, and a
  folder called something like `a[/x]b` ended commands in a traceback.
- `localghost save --extend` gives the route to the chosen service alone. Others
  that share its `labels` or `networks` through a YAML anchor or `<<:` got it too,
  or joined the hub's network. Where another service takes over all of the chosen
  one, as with `<<: *web`, it refuses and says how to write that instead.
- `localghost save --extend` leaves comments above what they are about. One above
  the next service, or the next key, ended up in the middle of what was added.
  Those in a list with a tag such as `!override`, above a `<<:` or a leading `---`,
  and in a file with nothing else in it were lost, and are kept as well. It refuses
  to lose one that it can't keep, such as those inside `[...]` or `{...}`, and says
  which.
- `localghost save --extend` keeps the file's own indentation and line endings. It
  wrote every file with two spaces, and in one with four a comment below a `|` or
  `>` text became part of that text. It also keeps an anchor that nothing uses yet,
  and the braces in `[{target: 80}]`.
- `localghost save --extend` reads the result back before it writes it, and refuses
  if anything else in the file would change. With certain comments around a list,
  it wrote an override that Docker Compose could not read.
- `localghost save --extend` refuses an override with a `%YAML 1.1` or `%TAG`
  directive and says to write it without one. It left the directive out of the
  file it wrote, and with it the meaning: `y: 0755` became `true: 0o755`.
- `localghost save --extend` explains an override it cannot read, such as one
  with an unquoted `2024-13-01`, instead of ending in a traceback.
- `localghost sessions logs --follow` waits for the rest of a character that is
  only half written, so accents and emoji no longer turn into replacement marks.
- `localghost sessions logs` and `sessions attach` say so when a log is missing
  or cannot be read, instead of ending in a traceback.
- `localghost sessions stop` and `restart` force-quit an application that ignores
  SIGTERM, and say that it has stopped. They said that it did not stop, and one
  started without `--detach` was indeed left running, with its port taken and no
  session to stop it by.
- `localghost sessions stop`, `restart` and a second Ctrl+C no longer refuse an
  application that is just ending. They could say that they can't tell whether
  the process is still the application, and leave its route and session behind.
- `localghost sessions stop` and `restart` work while the terminal that started
  the application is paused or its connection has stalled. They took ten seconds,
  said that the session did not stop, though it had, and exited 1.
- A second Ctrl+C in a terminal attached to an application started with
  `--detach`, or to a forward, force-quits it, as it does in `run`. It ended in a
  traceback and left the application running, and so did closing the terminal
  while the application was being stopped.
- Ctrl+C pressed twice by accident, or held down, no longer leaves the route of a
  run behind until the next command. The second one interrupted Docker as it was
  removing the route, or gave up on it right after force-quitting.
- The hub comes back with the next command after Ctrl+C stopped one that was
  replacing its container, as the first command after an upgrade does. Without
  trusted HTTPS that next command failed, with "has no healthcheck configured" or
  "exited (0)", and it took another one to start the hub.
- Commands that start the hub at the same moment take turns. When it had to be made
  or replaced, as by the first command after an upgrade, one of two failed, with
  "is already in use" or "is already in progress", and some of the time the hub
  was left stopped. Ctrl+Z doesn't suspend a command during its turn.
- What is printed after Ctrl+C starts on a line of its own, not on the end of the
  terminal's `^C`, in a run whose input is redirected or that otherwise stays in
  the terminal's own process.
- Pasting a lot into an application that isn't reading no longer freezes the run.
  From some 14 kB on Linux, and less elsewhere, neither its output nor Ctrl+C got
  through until it read. What is pasted now waits for it.
- What you type or paste right before Ctrl+Z reaches the application. It could be
  lost.
- Ctrl+S no longer keeps a run from ending, or an application from going on once
  it is left. Ctrl+C hung until Ctrl+Q was pressed, and `localghost sessions stop`
  took ten seconds and said that the session did not stop. An application left
  with Ctrl+Z, or by closing its terminal, stopped at the next thing it printed.
- `localghost sessions attach` says that a run has ended when it comes a moment
  too late for it. It said that it could not reach the background process, and
  named a missing file.
- `localghost sessions logs` finds the log of a run that ended while its terminal
  was paused, even if that terminal is then closed. It said "no logged project",
  though nothing had shown how the run ended.
- Closing the terminal that `localghost forward` was started from leaves the
  forward detached, as Ctrl+Z does. It was still listed as running in that
  terminal, and `localghost sessions restore` passed over it after a reboot.
- Closing the terminal of a Compose run, which leaves the stack running, exits 0
  as Ctrl+Z does. The exit status was 120.
- `localghost run` and `save` take `COMPOSE_PROJECT_NAME` from a `.env` that is
  not all UTF-8, as Compose does, and name a `.env` they may not read. Both ended
  in a traceback.
- A `.localghost.toml` that is not UTF-8 is named in a message instead of a
  traceback, and `localghost save --local` only adds its line to `.gitignore`. It
  wrote the whole file again, with its line endings changed, and failed if that
  was not UTF-8.
- A state folder that cannot be written, because it is read-only or the disk is
  full, no longer ends or freezes an application started with `localghost run`:
  detaching ended it, and a full disk stopped its output. `localghost status` and
  `sessions` still list what they can.
- A command that cannot use a file or folder says which one and why, instead of
  ending in a traceback. So does one whose output cannot be written, as on a full
  disk, and its exit status is 1, not 120.
- `localghost status` and `sessions` list the other projects when one is in a
  folder you may not look into. On Python 3.13 and older they ended in a
  traceback, as `restart` and `sessions stop` did for that project.
- A forward keeps going when the disk with its log is full. It ended as soon as
  it had something to say, such as that its server was back.
- A state file edited or damaged so that a value is of the wrong type, or a port
  out of range, no longer ends commands in a traceback. localghost does without
  the value, or names the session record or `tailscale.json` that is no use to it.
  `sessions stop` never signals a process number below 2, which would reach
  everything you run.
- The server for plain HTML folders keeps up with a page that asks for many files
  at once. Past the first few, each waited a second or more. A browser that
  leaves part way through no longer puts a traceback in the log.
- `localghost run` says in one line that a command isn't there with `--detach` or
  `--isolate` too, and that the path of its socket is longer than the system
  allows. Each put a traceback in the log or on the terminal.
- The status bar of a Compose run, or of one with `--isolate`, no longer says
  "starting" for good when `HTTP_PROXY` is set. It asked the proxy for the
  application, which only this machine can reach.
- Messages are printed when the `COLUMNS` environment variable is 0, as it can be
  where a terminal has no size. Most commands showed nothing at all.
- Two commands that change what localghost remembers of a project at the same
  moment no longer undo each other's change. `sessions stop` and the terminal that
  followed the forward could do so: its page went on saying "waiting", or
  `sessions restore` passed over it.

## [4.10.0] - 2026-12-28

### Added

- `localghost guide` prints a short offline guide for AI agents: the workflow,
  the rules, and an `AGENTS.md` snippet that points future agents at it.
  `localghost guide TOPIC` covers `run`, `save`, `compose`, `forward` and
  `troubleshoot`. `localghost --help` mentions it.
- `localghost guide docs` lists the full documentation, which now comes with the
  package, so it works offline and matches the installed version. `localghost
  guide docs PAGE SECTION` prints one section.
- `localghost sessions restore` brings back the background applications, Compose
  projects and forwards that were running when this machine last went down.
  What had already stopped stays stopped. The first `run`, `status` or
  `sessions` command after a restart says what is missing, and `status` keeps
  listing it. It works from the first restart after this upgrade.
- `restart` and `sessions stop` take several names. `restart A B` starts each in
  the background, carries on past a failure, and reports on them all.
- `status` and `sessions list` show whether each running application answers at
  its URL, and how long it has been up. A Compose project with a routed service
  down shows as `partly running`, and `run` starts the rest of it. In `--json`
  these are `health`, `up_since` and `restorable`.
- `tailnet = false` in `.localghost.toml` keeps an application off the tailnet
  while the hub is shared. For a Compose service it is the label
  `io.localghost.tailnet=false`, which `save` writes when the setting is there.
- `run` sets `LOCALGHOST_HOSTS` to every name an application is served at, such as
  `shop.localhost,shop.wrk`, for its settings to read. A Compose service gets it
  by listing it in `environment:` with no value.
- The Django settings check in `run` covers the tailnet name too. It is for a
  detected Django project, not a custom command or a Compose one.
- Vite 6.1 and later answers at an application's tailnet name, where it said
  "This host is not allowed". A Compose service needs
  `__VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS:` in its `environment:` once, and
  `run` warns when it finds Vite without it.

### Changed

- Tailnet devices are only given names under the tailnet suffix. They could reach
  any application by asking the gateway for its `.localhost` name, and the hub's
  local page, with project folders, by asking for its address. If a device relies
  on a `.localhost` name, such as from its hosts file, use the suffix instead.
- A tailnet suffix can't start with `localhost`, as those names never leave a
  machine.
- `run` says when a plain `docker compose` command would use a different project,
  such as with a `name:` in the Compose file. Each has its own volumes, so data
  could seem to be missing. The project `run` uses hasn't changed.
- `run` and `restart` refuse a Compose project called `localghost`, which is the
  hub's own.
- `status --json` and `sessions list --json` no longer include `bridge_yaml`,
  an internal definition that made up much of the output.
- `run --detach` on a Compose project without routing suggests `save` and then
  `run --detach`, rather than `save --run`, which runs in the foreground.

### Fixed

- `sessions` no longer mistakes another program for an application whose process
  ID it was given, which is most likely after a restart. `sessions stop` could
  then have stopped that program.
- On a tailnet shared over plain HTTP, applications get the `Tailscale-User-*`
  headers on every request. Most requests arrived without them, because the hub
  forgot the gateway's address right after looking it up.
- `sessions stop` keeps the session of a Compose project that Docker failed to
  stop, and a bridge Docker failed to remove is tried again. Both were dropped
  as if they had gone, for instance while Docker was down, and `sessions stop`
  now exits with status 1 for them.
- `status` lists a running application whose route the hub has dropped, and still
  shows remembered projects when Docker can't be reached. It then says `unknown`
  for the hub, and exits with status 1 as before.
- `save` no longer changes when a project is said to have last started.
- Two commands starting the same name in the background at the same moment no
  longer both succeed. The second says the name has just been started.
- A detached application that listens on the wrong port is explained in its log
  after ten seconds, where there was only a ghost page and an empty log. This
  needs a native Linux Docker daemon.
- `run --detach` no longer holds a terminal when the application is already
  running in the background. It connected to it, as a plain `run` does.
- `run -C` with a relative path, such as `run -C app`, remembers the full path.
  `restart NAME` from another directory said the project no longer existed, and
  `sessions list` showed it as missing. Run an affected project once more to
  correct it.
- `restart --dry-run` shows the plan for an application that is running. It said
  the application's own port was in use, then failed because it was running.
- `save --extend` keeps `root` in `.localghost.toml`. It dropped the setting, so
  the next `run` could not find the application. `save --type compose --extend`
  keeps `name`, too.
- `save --isolate` on a detected project type saved a random host port as the
  application's own port. Correct the `port` in a config saved that way by hand.

## [4.9.0] - 2026-12-09

### Fixed

- Isolated runs can resolve names where the host's DNS resolver is on
  loopback, such as systemd-resolved. Programs that query it directly, such
  as the Stripe CLI and other Go binaries, failed with "connection refused".
- `save` without `--run` no longer fails because the port it was given, or a
  custom command's port, is busy at that moment.

### Changed

- `--type` beside a custom command now supplies that type's default port, so
  `run --type vite -- just dev {port}` needs no `--port`. It was ignored
  before. `--port` and a saved port still win.

## [4.8.0] - 2026-12-07

### Added

- Phones can trust a tailnet hub's HTTPS. The hub page at
  `http://localghost.<suffix>` gains a "Trust this hub on your phone" section
  with the download, the fingerprint and the Android and iOS steps, and the
  gateway serves the root as a phone-installable certificate at `/root.crt`.
  On a phone that section comes first, with that phone's steps open; on a
  computer it is folded. The gateway learns the device's OS from Tailscale and
  falls back to the browser's User-Agent. `localghost tailscale status` prints
  the fingerprint to compare it with. The root still vouches only for names
  under the suffix. The hub image is rebuilt with the release.

- Clicking "Running" on the hub page drops down the command that stops that
  project: `docker compose -p <name> stop` for a Compose project, which works
  however the stack was started, and `uvx localghost sessions stop <name>` for
  anything else. Click it to copy.

- On Linux, `sessions list` names the terminal a foreground project runs in,
  such as `foreground in Ghostty (pts/0)`, and `restart` and `sessions logs`
  say "running in the foreground in Ghostty (pts/0)" instead of "in another
  terminal". Only terminals localghost recognises are named, among them
  Ghostty, GNOME Terminal, Konsole, kitty, WezTerm, tmux and SSH sessions.

### Changed

- The tailnet gateway refuses to serve a root that is not name-constrained to
  exactly its suffix, on every download path.

### Fixed

- The hub page no longer says a running project is "in the foreground". It
  read that from how localghost last started the project, so a stack started
  some other way, such as a plain `docker compose up -d`, was described as
  held by a terminal that did not exist. It now reads just "Running", or
  "Running detached" when localghost started it detached.

- The hub page no longer overflows a phone's screen: long fingerprints and
  commands wrap.

- A host application that died without Localghost seeing it, such as one killed
  by the kernel for lack of memory, left its route answering 502 until the next
  `localghost` command. The bridge now checks every ten seconds that something
  still listens on the port, and the hub shows the ghost page within about half
  a minute. A running `run` or `forward` picks this up when it is next started.

- A detached app, an attached run's supervisor or a forward's leader started
  from a short-lived systemd scope, such as an agent session, a terminal tab
  later closed or an SSH login, was killed when that scope ended. Where a
  systemd user manager exists they now run in a scope of their own.

## [4.7.0] - 2026-11-08

### Added

- `localghost forward NAME PORT` gives a hostname to a server Localghost did not
  start, such as a debugger session or a `docker run -p` container. The route
  follows the port: it goes down (to the ghost page) when nothing listens and
  returns when a server does. Options are `--detach` and `--no-status-bar`;
  `forward NAME` reuses a remembered forward's port. `restart`, `sessions list`,
  `sessions logs`, `sessions attach` and `sessions stop` work on forwards. A
  forward has its own ghost page, showing its port, so the hub image is rebuilt
  with the release.
- `run` suggests `forward` when its port is held by a server started from inside
  the project.

### Changed

- `sessions list --json` can now report `mode: "forward"` and `type: "forward"`
  with `directory: null`. Consumers that assume a directory string need to handle
  it. Session records gain a `route` field and registry entries an optional
  `forward_state`, so an older Localghost may list new ones as unreadable.
- Printed URLs and the status bar's URLs are terminal hyperlinks (OSC 8) where
  the terminal supports them. The bar shows each URL as its bare host, such as
  `blog.localhost`, linked to the full address; the URLs printed above it keep
  their scheme.

## [4.6.0] - 2026-10-30

### Added

- Ctrl+Z detaches a foreground `run`: the application keeps running and is then
  managed like `run --detach`. The status bar shows the key.
- `sessions attach NAME` brings a running host application back into a terminal,
  and plain `run` does the same for a detached one. Typing reaches the
  application unless it was started with `--detach`, which shows output only.
- Foreground runs from a terminal are logged, so `sessions logs` works on them.

### Changed

- Closing the terminal of a foreground `run` now detaches it, leaving a session
  to stop or follow. Without a terminal, a run still ends with its caller.
- A host run from a terminal puts the application on a pseudo-terminal one row
  shorter than yours, owned by a background process. It now has a controlling
  terminal, so prompts through `/dev/tty` work. `LOCALGHOST_LEGACY_RUN=1` goes
  back to the old way.
- `sessions stop` gives every host application ten seconds to exit, up from two
  for `--detach` runs. It still returns as soon as the application exits.
- Session records gain a field, so an older localghost lists new ones as
  unreadable.
- Compose's own shortcut menu is off under `localghost run`, as it drew over
  the status bar.

### Fixed

- `run` on a project whose fixed port is held by its own running copy says it is
  already running instead of reporting a port conflict.
- Ctrl+C on a foreground Compose `run` reports `Stopped` and exits 130 instead
  of aborting, and a repeat after two seconds forces the stop.

## [4.5.1] - 2026-10-30

### Fixed

- `restart` brings a project back with the `--type`, `--project-root`,
  `--port`, `--config`, `--isolate`, and command it was last run with, instead
  of detecting afresh and failing when there was nothing to detect. Projects
  last run before this release have nothing remembered until their next `run`.

## [4.5.0] - 2026-10-23

### Changed

- `tailscale trust` says when the root was already trusted, instead of
  repeating the first-trust message. It still refreshes the trust stores.
- `sessions list` marks running projects in green, dims stopped ones, and
  flags a missing directory in yellow.
- `sessions list --running` and `--stopped` list only projects in that state,
  without the state column.
- Bare `localghost` lists the five most recently started stopped projects
  whose directories still exist, instead of every remembered project, and
  points to `localghost sessions` for the rest. Running projects show under
  Active routes, or under "Running without the hub" when the hub is stopped.
  `--json` still includes every remembered project.
- Bare `localghost` and `status` drop the redundant "Localghost status"
  heading.
- `sessions forget --missing` forgets every stopped project whose directory
  no longer exists.
- Active routes render as the same plain list as the rest of the status
  screen instead of a boxed table, and the screen's sections are separated by
  blank lines.
- The `run` plan block colours its labels and values like the other status
  blocks, and includes the Tailnet URL as a row.
- Long hints, messages, and status values no longer wrap mid-value on a
  terminal, so fingerprints and paths copy cleanly.
- An unknown project name gets the same error from `restart`, `sessions
  stop`, `sessions logs`, and `sessions forget`: close matches instead of
  every remembered name, and a pointer to `localghost sessions`. `stop` only
  suggests running projects. A bare `forget` names `--missing` among its
  choices.
- Every suggested command matches how localghost was run: `uvx localghost …`
  when it was started with `uvx`, plain `localghost …` when it is installed.
  The hints after `hub up` no longer always say `uvx`, and the rest no longer
  assume an install. The tailnet trust command for other machines always uses
  `uvx`.
- Suggested-command labels read as short instructions: "List all
  projects", "Check HTTPS trust" (now pointing at bare `localghost trust`),
  "Trust on other machines", and "Retry when the gateway is up".
- `tailscale status`, `tailscale trust`, and `tailscale unshare` show the
  wordmark like the rest of their group, and `trust` and `tailscale status`
  drop the headings that repeated the command name.

Scripts that parse the human-readable `status` text should switch to
`status --json`: the "Remembered projects" block is now "Recent projects",
and piped Active routes print as `host: location` rows under an unindented
heading. The JSON output is unchanged.

### Deprecated

- `sessions clean` is hidden. Stopped sessions' bridges are already removed
  automatically and their records are replaced on the next run, so it only
  discarded logs early. It still works for existing scripts.

### Fixed

- A stopped project's tailnet hostname keeps its localghost certificate, so
  its ghost page is served over trusted HTTPS instead of with Traefik's
  default certificate.

## [4.4.0] - 2026-10-14

### Added

- A `.localghost.local.toml` beside `.localghost.toml` overrides its `[run]`
  settings key by key, for personal settings kept out of version control.
  `save --local` writes the settings that differ from the shared file to it,
  and adds it to `.gitignore` when git would otherwise commit it. A plain
  `save` ignores it, so personal settings never reach the shared file.

## [4.3.0] - 2026-10-13

### Added

- An `html` project type serves a folder with an `index.html`, so `/inner/`
  serves `inner/index.html`, and updates open pages when a file they use
  changes: stylesheets are swapped in place, anything else reloads the page.
  Dotfiles and dot-directories are not served. It only applies when no other
  project type is detected; pass `--type html` to force it.

### Changed

- The remaining messages and docs say OAuth credential rather than OAuth
  client, as the Trust credentials page does.

## [4.2.1] - 2026-10-12

### Changed

- `tailscale unshare --forget-credential` points at the admin console to
  revoke the OAuth client too, since removing it from this machine's keyring
  leaves the client itself in place.
- Admin-console links use `console.tailscale.com`, with OAuth clients on the
  renamed Trust credentials page, and unshare and a split-DNS conflict now
  link the Machines and DNS pages.
- Share's setup skips the policy-file step when a tailnet device already
  carries the tag, such as this hub's own earlier gateway.
- Share's setup and errors use the console's own names: an OAuth credential
  with the DNS: Write and Auth Keys: Write scopes, and its Client ID.

## [4.2.0] - 2026-10-12

### Added

- `run --isolate`, or `[run] isolate = true` (written by `save --isolate`),
  runs a host application in its own network namespace through
  [pasta](https://passt.top/), so it keeps its usual port, and its helper
  servers theirs, whatever the host or another run already holds. The route
  points at a host port from the kernel's ephemeral range instead. Without
  Linux and pasta the run warns and goes ahead unisolated. Where it is
  available, a busy-port error or warning suggests retrying with `--isolate`.
- `sessions list` tags a running isolated session `isolated`, beside
  `detached` or `foreground`, and the hub's welcome page says "Running
  detached, isolated". `sessions list --json` gains `isolated` on the session.
- With tailnet hosting enabled, `http://localghost.<suffix>` is the hub's page
  on the tailnet: its projects linked under the suffix, and for a private
  suffix the pinned trust command, fingerprint, and root download. Read over
  the tailnet, the hub's pages list only running projects, without their
  local folders.
  `tailscale status` shows its address.
- `tailscale trust` no longer needs a fingerprint. It finds the hub in the
  local Tailscale client's network map, by suffix, machine, or gateway
  device, and asks the gateway at its tailnet address for its suffix and
  root, so the tailnet vouches for what is installed and split DNS cannot
  redirect it. Two hubs claiming one suffix must be told apart by device.
  Without the tailscale CLI it falls back to the DNS download and warns;
  `--fingerprint` still pins it. Enable and `tailscale status` now offer the
  plain command, with the fingerprint as a note for clients without the CLI.

### Changed

- `tailscale enable` and `tailscale disable` are now `tailscale share` and
  `tailscale unshare`: one machine shares its hub, the others trust it. The
  old names remain as deprecated aliases.
- `tailscale unshare` keeps the OAuth credential in the system keyring, so
  sharing again needs no setup, and says how to remove it:
  `unshare --forget-credential`, which also works once the hub is unshared.
- `localghost`, `trust`, and `traefik` are reserved project names: the hub
  answers at those names itself, so a project there was never reachable.
- `http://trust.<suffix>` is deprecated in favor of `localghost.<suffix>`. It
  still serves the root certificate to earlier CLIs and redirects browsers.
- A custom command that takes `{port}` walks past a busy port to the next free
  one, as the built-in types do with their defaults, instead of refusing to
  start. A command that names its own port stays strict. `save` keeps the port
  asked for rather than the one a busy run walked to.

### Fixed

- Not-found pages read over the tailnet link projects under the tailnet
  suffix instead of `.localhost`. The trust commands `tailscale status`
  prints now start with `uvx`, so they run on a machine without localghost.
- A detached run now relays a loopback-bound application from the Docker
  gateway, as a foreground run does. Before, the hub answered 502 for such an
  application -- a Vite or Astro dev server, or Django's default `runserver`
  -- whenever it was started with `--detach` or restarted detached.

## [4.1.0] - 2026-10-09

### Changed

- A host project in a folder with a generic name, such as `web`, `app`,
  `frontend`, `src`, `dist` or `build`, is named after the folder above it
  inside the same repository, so `cineshelf/web` serves at
  `cineshelf.localhost`. The climb stops at the repository root or a folder
  holding `.localghost.toml`, a project already remembered under its folder
  name keeps it, and `save` writes the name into `.localghost.toml` for such a
  folder. Compose projects are unchanged.
- The hub's welcome page lists running projects first by name, then the rest
  by when they last started, with stopped projects' links in a lighter green.
  It drops the "Remembered projects" heading and the restart hint, and the
  "copied" note on a command is now a badge.

## [4.0.1] - 2026-10-09

### Changed

- `sessions` and `status` mark a remembered project whose directory no
  longer exists with `(missing)`, and `sessions list --json` gains
  `directory_exists`. Such projects are never forgotten automatically, since
  a directory can be absent only for now; `sessions forget NAME` drops one.

### Fixed

- A detached application that exited, or every one after a reboot, left its
  bridge running, so the hub kept routing to it and its welcome page showed
  the project as running while requests answered 502. `sessions`, `status`,
  `run`, `restart` and `hub up` now take those bridges down, all at once, and
  say so ("Removing route for NAME, which stopped outside localghost…"),
  keeping the session record so its log can still be read.

## [4.0.0] - 2026-10-09

Breaking: `sessions list --json` changes shape, and `[run].framework` is no
longer read.

### Added

- `localghost restart [NAME]` brings a project back in one step. It stops the
  project if it is running, then starts it again from its remembered
  directory, re-reading `.localghost.toml` and the rest of its setup. It runs
  the way the project last ran, foreground or detached, unless
  `--foreground` or `--detach` says otherwise. A project running in the
  foreground of another terminal is stopped and taken over after you confirm.
  With no `NAME`, it restarts the remembered project containing the current
  directory, or opens the picker outside one.
- Foreground runs are recorded as sessions while they run, so `sessions`
  shows them and `sessions stop` or `restart` from another terminal can end
  them.
- `localghost sessions forget` replaces the top-level `forget`. It also
  removes the project's stopped session records and refuses a running
  project; `--all` keeps running projects.

### Changed

- **Breaking:** `sessions list` (and bare `sessions`) lists remembered
  projects with whether each is running and how, instead of raw session
  records. `--json` is now a list of projects: the registry entry's fields
  plus `state` and `session` (the newest session record, or `null`).
- `sessions logs` and `sessions stop` take a project name as well as a
  session ID; an exact ID wins. Messages print name-based commands.
- `run` refuses to start a project whose name is already served from another
  directory, such as a second worktree of the same repository, and suggests
  `--name`. Starting a project removes its stopped session records.
- `status` shows each remembered project's state and run mode, and its
  `--json` `remembered` list holds the same project objects as
  `sessions list --json`, gaining `detached`, `state` and `session`.
- Registry entries gain `detached`, recording how the project last ran;
  session records gain `detached` too. Older files read as before.
- Ghost pages and the welcome page suggest `localghost restart` and
  `localghost sessions forget`.
- The welcome page at `http://localhost`, and the not-found page's project
  list, show a running project as "Running in the foreground" or "Running
  detached", using Traefik's own router list, and the rest by when they last
  started.

### Removed

- `[run].framework` in `.localghost.toml`, deprecated since 2.0. A file that
  still uses it is rejected with the fix: rename it to `[run].type`.

### Deprecated

- `localghost summon` is a hidden alias for `restart`, and the top-level
  `localghost forget` for `sessions forget`. Both still work and print a
  deprecation notice.

## [3.3.0] - 2026-09-30

### Added

- Tailnet requests name the person behind them. With tailnet hosting enabled,
  applications receive the `Tailscale-User-Login`, `Tailscale-User-Name` and
  `Tailscale-User-Profile-Pic` headers Tailscale Serve would set, so an
  application written for Serve reads them unchanged and a shared development
  app can skip its own sign-in. The gateway answers who owns a tailnet address
  from the node it runs, and the `localghost-client` middleware records the
  answer after dropping whatever the client claimed. Tagged devices arrive as
  `tagged-devices`, as under Serve. See
  [Tailnet identity](docs/integrating-applications.md#tailnet-identity).

### Changed

- The tailnet gateway is named after the hosting machine's own tailnet name
  (`localghost-<machine>`) instead of the suffix, and its tailnet state
  volume follows the same name. Hubs enabled earlier keep their
  `localghost-<suffix>` device and volume until they are next disabled.
- The detected tailnet suffix is this machine's own tailnet short name
  (`shop.wrk` on a machine named `wrk`) rather than the tailnet's MagicDNS
  label, so each hosting machine gets its own suffix by default. The tailnet
  label remains the fallback when the short name is a public word.
- `localghost tailscale enable --suffix <new>` switches a hub that is
  already enabled to another suffix on the same gateway device: split DNS
  moves in one change, the new suffix's HTTPS root is prepared, and the hub
  is recreated, with a rollback to the old suffix if that fails. No auth key
  is created and no offline device is left behind. Without `--suffix`,
  enable detects the suffix again, so renaming the machine in the admin
  console and running enable follows it.
- The run summary before `localghost run` starts an application is marked
  by a mint bar down its left edge instead of a framed box, and is headed by
  the application's name and type (`Running shop (django)`, `Dry run: shop
  (compose)`) in place of its `Type` and `Project` rows. A custom command
  leaves the type out; its Command row already says what runs.
- `localghost tailscale status` and enable's summary drop the `Tailnet
  HTTPS` row, and the `Tailnet` row unless `--tailnet` named one. The share
  command reads `Trust https://*.<suffix> on other machines`; a public suffix
  shows its HTTP-only notice in its place.
- Warnings print as a yellow heading with bulleted lines instead of a framed
  box, matching the rest of localghost's output. A failed foreground run
  reports a single line naming what ran (`✗ shop exited with status N.`) in place of a
  warning suggesting `--no-status-bar`, and the report after a foreground run
  is headed by the localghost wordmark so it stands apart from the
  application's own output.
- `localghost tailscale disable` says so when no credential is stored in the
  system keyring, as happens after an enable that predates 3.0.0, and names
  the one scope it needs, `dns:write`, instead of showing a bare prompt. It
  also reports when it removes the stored credential.

### Fixed

- Stopping a foreground `localghost run` with Ctrl+C reports what stopped
  (`Stopped shop.`) instead of an "Application exited" warning about status 130. The
  exit status stays 130.
- `localghost tailscale disable` reports "Reconciling hub…" when it recreates
  a running hub without the gateway, instead of "Starting hub…", which read as
  though it had started a stopped one.
- Trust commands check for `mkcert` before doing any work, so a missing
  `mkcert` no longer surfaces only after `localghost tailscale trust` has
  downloaded the root or `localghost trust install` has prepared it. The error
  also no longer sends `tailscale trust` and `trust remove` users to
  `localghost trust install`.

## [3.2.1] - 2026-09-14

### Changed

- Tailnet requests reach applications with the requesting device's tailnet
  address instead of the gateway container's. The gateway replaces whatever
  forwarded headers a tailnet client sent with its real address on plain HTTP,
  and names it in a PROXY protocol header on the HTTPS passthrough. With
  tailnet hosting enabled, Traefik believes forwarded headers on `web` and
  PROXY headers on `websecure` from private addresses. See
  [Client addresses](docs/integrating-applications.md#client-addresses).
- Requests from this machine reach applications as `127.0.0.1` rather than
  Docker's gateway address. A new `localghost-client` middleware on every
  entrypoint renames the address Docker delivers published-port connections
  from -- the bridge gateway on a native daemon, the VM's gateway under Docker
  Desktop -- before Traefik writes `X-Forwarded-For` and `X-Real-Ip`.

### Fixed

- A host run's bridge no longer overwrites what the hub tells the application
  about the request. Caddy replaced `X-Forwarded-Proto` with `http` and
  `X-Forwarded-For` with Traefik's container address, so a Django project
  following the `SECURE_PROXY_SSL_HEADER` advice saw every HTTPS request as
  plain HTTP. The bridge now passes the hub's values through unchanged.

## [3.2.0] - 2026-09-12

### Added

- A foreground `run` whose application binds only loopback is now relayed to
  rather than left unreachable. The relay listens on the Docker gateway address
  alone, on the same port the application took, so the hub reaches it while
  the LAN and any tailnet address cannot. Dev scripts that swallow `--host`
  therefore work without being changed. With a native Linux daemon, where no
  gateway can be found or bound, the run ends with an explanation instead of
  waiting forever. Docker Desktop for Linux and rootless Docker report a
  gateway that is not an address of the host; their route to the host reaches
  loopback on its own, so a loopback bind is left alone there as on macOS.
- A run whose application comes up on a port other than the one it planned --
  typically a `dev` script that drops `--port` -- no longer waits forever
  behind a 502. On a native Linux Docker daemon it relays the planned port to
  the application when exactly one address is listening, in the range the tool
  would pick for itself; otherwise it stops with an error naming every address
  the application is listening on.

### Changed

- The hub's welcome page lists remembered projects as rows, each with its
  hostname, type, directory and last start, and says what to do when nothing
  has been remembered yet. The Traefik dashboard and documentation links moved
  into a footer shared by the offline and not-found pages, which now carry the
  same links beside the wordmark that leads back to the hub.
- Where the relay is available, the generated Vite and Astro commands no
  longer pass `--host 0.0.0.0`, which exposed the application port to the LAN.
  They still pass it wherever no relay can be raised. Availability is proven
  by binding the gateway address rather than taken from Docker's report of it,
  and a bridge with IPv6 enabled, which reports a gateway per family, yields
  the IPv4 one.
- Relaying and diagnosing no longer depend on the status bar being drawn. A
  piped run, a dumb terminal or `--no-status-bar` got neither, and waited.
- The readiness probe resolves `localhost` rather than dialling 127.0.0.1, so
  an application bound only to the IPv6 loopback is seen. A loopback bind no
  longer counts as ready on its own, since the hub cannot reach it unrelayed.
- Choosing the next free port now says which port was passed over and what is
  holding it. Walking on silently hid the one fact that explains a dev server
  starting somewhere the public URL does not point.
- `run` refuses to start when something is already listening on the planned
  port, instead of warning and starting anyway onto a URL that then serves
  whatever was already there. On Linux the error names the process holding the
  port and its working directory, so the project to go and stop is identified
  rather than left as a dead end, and the message says how to get past it
  either way.
- A `vite` or `astro` project whose `dev` script does not invoke the tool
  itself -- a wrapper script or a task runner -- now warns that `--port` and
  `--host` cannot be enforced through it. npm forwards those flags to the
  script, which is free to drop them, and the dev server then picks its own
  port or binds loopback where the public URL cannot reach it.

### Fixed

- Teardown output after Ctrl+C ran on from the terminal's own `^C` echo
  (`^CStopping bridge...`). The echo now gets a line of its own, on a
  terminal only, so redirected output gains no stray blank line.
- A host port held only over IPv6 was reported free, because availability was
  checked by binding the IPv4 wildcard alone. `run` planned that port anyway
  and aimed the bridge at it while the application started somewhere else.
  Both address families are now checked, so a port taken over either one is
  stepped past exactly as an IPv4 one always was.
- Setting or releasing the status bar's scrolling region left the cursor at
  the top of the screen, so the application's own output overwrote the
  wordmark and the run configuration block from row 1 instead of continuing
  below them. Resizing the window did the same thing mid-run, and ending a run
  handed the shell back a prompt at row 1.

## [3.1.0] - 2026-09-08

### Changed

- A tailnet suffix that names a public TLD or reserved zone (`work`, `dev`,
  two-letter country codes, …) is no longer refused. It routes over HTTP only:
  no tailnet root is minted for it, the gateway skips the `trust.<suffix>`
  page and the 443 proxy, and `enable`, `hub up` and `tailscale status` say
  so. State saved by earlier releases with such a suffix loads again instead
  of blocking `hub up` and `tailscale disable`. Suffix detection never picks
  a public label; pass one with `--suffix` deliberately.
- The bundled CA provider plugin gained a `mode` option: `http` mirrors
  routers onto its suffix without a signer and publishes no certificates.
  The tailnet Traefik command now selects each provider's mode from the
  `LOCALGHOST_LOCALHOST_CA_MODE` and `LOCALGHOST_TAILNET_CA_MODE` variables,
  so one command covers every combination of localhost and tailnet HTTPS.

### Fixed

- `localghost forget` with no name now lists the remembered project names in
  its usage error instead of only asking for one.
- With tailnet hosting enabled, the hub's Traefik command dropped the ghost
  page fallback plugin and the certificate registry that the HTTPS overlay
  adds. The tailnet HTTPS overlay now carries both.

## [3.0.0] - 2026-09-08

### Added

- Ghost pages: the hub now remembers every project it routes and serves a
  friendly offline page (HTTP 503) for stopped projects instead of a bare
  404, including the directory and command needed to start them again.
  Unknown hostnames get a page listing remembered projects. New
  `localghost forget` command drops entries. A hub started from the
  self-contained `compose.yaml` is recreated once by the first CLI
  reconcile, which adds the registry mount.
- The bare `http://localhost` hostname now serves the hub's welcome page —
  logo, remembered projects, and links to the Traefik dashboard and
  documentation. Ghost pages share the documentation site's styling.
- On an HTTPS hub, the certificate authority now keeps issuing certificates
  for remembered hostnames, so ghost pages serve over `https://` without
  browser warnings after a project stops.
- New `localghost summon <name>` runs a remembered project from its recorded
  directory, from anywhere; bare `summon` opens an interactive picker on a
  terminal (Enter summons, Delete forgets) and prints a plain listing when
  piped. Ghost pages now offer `summon`/`forget` as click-to-copy command
  chips.
- `localghost hub` groups the shared Traefik container's commands: `hub up`,
  `hub down`, and a new `hub logs [-f]` that no longer requires knowing the
  container's generated name.
- `localghost status` reports hub state, HTTPS, active routes, and remembered
  projects, with `--json` for scripts.
- `localghost trust` gained `install`, `remove`, and `status` subcommands.
- `localghost sessions logs` follows a detached session's output with `-f`, and
  reads Compose sessions' logs from Compose, which `manage attach` never could.
- `summon` now forwards run options (`--port`, `--detach`, `--dry-run`, and the
  rest) instead of ignoring them, and both `summon` and `forget` complete
  remembered project names in the shell.

- Added opt-in tailnet hosting with `localghost tailscale enable`, `status`,
  `trust`, and `disable`. A dedicated tagged userspace gateway, split DNS, and
  suffix-specific CA mirror every supported `.localhost` project, secondary,
  and dashboard route without publishing the hub to the LAN or internet.
- Added a generic suffix mode to the local CA provider. The tailnet provider
  derives routes from the same Docker labels as localhost and references the
  original Docker services and middleware, avoiding a second application
  configuration path.
- `localghost tailscale enable` defaults to the OAuth credential's own tailnet
  and infers its short suffix from the connected Tailscale client; both remain
  available as explicit overrides.
- `localghost tailscale enable` now guides the one-time admin-console setup
  when no credential is present — the device-tag policy entry and the scoped
  OAuth client — and translates tag and scope rejections from the Tailscale
  API into the exact console fix. A working credential is stored in the system
  keyring so `disable` and re-enable need no re-entry; `disable` deletes it.
- While tailnet hosting is enabled, the pinned status bar of a foreground
  run shows the mirrored tailnet URL beside the `.localhost` URL. On narrow
  windows the hint is dropped first, then the tailnet URL, so the primary URL
  always survives.
- The tailnet gateway now carries a Docker healthcheck — the gateway binary
  probing its own health listener, which starts only once the node is
  enrolled and every tailnet listener is up — and `localghost tailscale
  status` reports that observed state as `Gateway health`.

### Changed

- Foreground runs now leave a persistent exit-status diagnosis after the
  transient URL display is removed, with a plain-output fallback hint.
- Trust-store operations stage each selected public root in an isolated mkcert
  `CAROOT`, so managing one public root cannot silently target another.
- Zen NSS nicknames now carry the authority's suffix, so a client can trust the
  `.localhost` root and a tailnet root at the same time. Installing one no
  longer sweeps the other out of the profile; each authority only replaces its
  own superseded entries.
- Trusting a tailnet root now removes a superseded root from this client's
  trust stores before overwriting it on disk. A rotated hub authority — after
  a CA volume purge — no longer leaves an unremovable root trusted under the
  same subject name.
- New tailnet roots are name-constrained to their own suffix, so the anchor a
  client installs cannot vouch for any other name. Existing unconstrained
  roots keep working and gain the constraint when the CA volumes are purged.
- `localghost tailscale trust` accepts an optional `--fingerprint`, verified
  against the downloaded root before anything is installed, so a client can
  pin the value shown by `localghost trust status` on the hosting machine
  instead of trusting the tailnet path alone.
- The certificate-authority bootstrap now runs a binary compiled into the hub
  image instead of `go run` in a throwaway toolchain container, cutting a
  repeat `localghost trust` from about nine seconds to under two and removing
  the Go image download from a first-time setup.
- Starting or reconciling the hub no longer re-checks the build of images that
  already exist. Hub images are tagged with the CLI's version, so the check
  could only ever be a cache hit; skipping it takes a reconcile of a running
  hub from about 2.6 seconds to 1.4. `localghost hub up --rebuild` forces the build
  after editing the bundled Traefik plugin or gateway sources.
- `localghost hub down` now removes containers the current compose files no longer
  describe, matching how application teardown already worked. A lost tailnet
  state file previously left the gateway running and, with it attached, the
  hub network could not be removed either.
- Trust setup now explains before installation that sudo may be requested for
  the system trust store.
- Tailscale enable now offers automatic tailnet trust only when localhost trust
  was already enabled; otherwise it remains non-privileged and points to the
  standard trust command.
- `localghost trust install`, `trust status`, and `trust remove` now manage the
  active tailnet authority alongside `.localhost`; `tailscale trust` remains a
  compatibility alias.
- Tailnet trust downloads use the enrolled gateway address directly, avoiding
  stale public-DNS cache entries for private suffixes such as `.work`.
- Tailnet authorities use suffix-specific certificate subjects and versioned
  CA volumes, preventing trust-store collisions with the `.localhost` root.
- Replaced `localghost generate` with the project-oriented `localghost save`.
  Saving now has one contract across project types: host and custom runs are
  recorded in `.localghost.toml`, Compose integration is written to
  `compose.override.yaml`, and Dockerfile-only projects can be saved as a new
  `compose.yaml`.
- `localghost save` takes the same `--type` as `run` — `compose`,
  `dockerfile`, or a host framework — and detects it when omitted. Options
  that only apply to one kind of project (`--file`, `--service`, `--output`
  for Compose and Dockerfile; `--name`, `--config`, and a trailing command
  for host runs) are rejected with a message naming the resolved type.
  `--project-root` pins a Compose directory just as it does for `run`.
- `localghost run` is now strictly read-only. `run --save` is replaced by
  `save --run`, and `run --service` moves to `save --service`.
- `save` rejects `--name` for a Compose project: its name always comes from
  Docker (`COMPOSE_PROJECT_NAME`, the `.env` file, or the directory name),
  never from a flag — a `--name` there would have moved only the ghost-page
  registry entry, leaving it pointing at a hostname no router serves.
- `save --run` now validates the Compose routing before starting, where the
  removed `run --save` skipped that check.
- `--root` is renamed `--project-root` so it stops reading as a synonym of
  `--directory`.
- Explicit `type = "compose"` run configuration now resolves type ambiguity
  without bypassing validation of the resolved Compose routing model.
- An explicit `save --type` is remembered in `.localghost.toml`, so a Compose
  project that shares a directory with a framework can be pinned once with
  `save --type compose` instead of needing `run --type compose` every time.
  A detected type writes no pin: detection only succeeds when there is
  nothing to remember.
- A bare `localghost` now reports status instead of starting the hub. Use
  `localghost hub up`, or just `localghost run`, which starts the hub itself.
- `localghost down` is now `localghost hub down`. The old spelling read as
  "stop my application" but stops the container every project on the machine
  routes through.
- A bare `localghost trust` now reports trust status instead of installing the
  public root; use `localghost trust install`. Bare lifecycle namespaces now
  report when invoked and never change anything.

### Fixed

- `run --project-root` now discovers `.localghost.toml` inside the explicitly
  pinned root, including when that root is below the invocation directory.
- A Compose save no longer aborts after writing its override when an existing
  `.localghost.toml` refuses the supplementary Compose type pin; it warns and
  still records the saved project.
- `save --output` no longer pins `type = "compose"`: the flag names an
  output file rather than a project root, so there is no root the pin can be
  sure of.
- A Compose save now refuses to write an override that Docker Compose would
  ignore, or one that would silence the override a project already uses.
  Compose merges only the first override name it finds — `compose.override.yml`,
  then `compose.override.yaml`, then `docker-compose.override.yml`, then
  `docker-compose.override.yaml` — so the default output used to disable a
  project's whole `docker-compose.override.yml` (build targets, volumes,
  environment) without a word. The error names the file to `--extend` instead.
- `--output` may now be combined with `--run` when it names an override
  Compose merges by itself, which is the only route a project with an existing
  `docker-compose.override.yml` has to `save ... --run` at all. A genuinely
  nonstandard output is still rejected.
- `--extend` no longer rewraps long lines in services it does not touch. The
  refolded text parsed back to the same value, but it filled the diff under
  review with churn and trailing whitespace.
- The error raised when a service's port cannot be guessed now names the
  whole `localghost save --port` command so it can be pasted as is.
- `--dry-run` now labels each file it would write on stderr, so a save that
  previews two files (a Compose override and its type pin) reads as two
  files. File contents alone still go to stdout.
- Plain (piped) output no longer hard-wraps long paths at 80 columns.
- The foreground `run` banner no longer mentions terminal-multiplexer keys;
  it says to press Ctrl+C.
- `localghost status` suggests `localghost run` when the hub is stopped or
  serving no routes.
- An unconfigured Compose project's error now names `localghost save --run`
  as the single next step.
- `run --detach` on a Compose stack that is already detached now points at
  the live session instead of recording a second one for the same
  containers, where stopping either record took the whole stack down. Both
  branches now also name the `sessions stop` command.

### Removed

- `run --save`, `run --service`, and the deprecated `--framework` alias.
- The `localghost generate` command; use `localghost save`.
- The `--root` spelling; use `--project-root`.
- `localghost --status`, `trust --status`, and `trust --remove`.
- Top-level `localghost down`; use `localghost hub down`.
- The `localghost manage` group; use `localghost sessions`. Its `attach`
  subcommand is now `sessions logs`.

## [2.1.0] - 2026-08-26

### Added

- A foreground `localghost run` now pins the public URL to the last row of the
  terminal for as long as the application runs, rather than printing it once
  and letting the application's own output scroll it away. It is drawn before
  the hub is reconciled, so the URL is on screen for the slowest part of a
  cold start, and it names the step it is waiting on. The scrolling region
  keeps its top margin at row 1, so the terminal's own scrollback is
  unaffected.
- The status bar doubles as a readiness signal. It opens with a spinner and a
  dimmed URL and switches to a solid one once the application first answers —
  a host application is probed on its port, a Compose project through its own
  route — so it reports when the URL is worth opening instead of inviting a
  click that would return a gateway error.
- `localghost run --no-status-bar` turns the bar off. It is also skipped
  automatically when output is not a terminal, on `dumb` terminals, in windows
  narrower than 40 columns, and for `--detach` and `--dry-run` runs, none of
  which have a foreground lifetime to span.
- `localghost run` now warns when something is already serving on the
  application's port, sampled immediately before the application is launched.
  It usually means the application is about to fail to bind, which previously
  surfaced only as the application's own error.

## [2.0.1] - 2026-08-24

### Fixed

- `localghost run` on a Compose project now derives the project name the same
  way `generate` does — `COMPOSE_PROJECT_NAME`, then a `.env` file, then the
  directory — instead of always using the directory name. It previously forced
  its own name onto `docker compose`, so `localghost run` and a plain
  `docker compose up` built two different projects from one directory and
  ignored the name the project had configured for itself.

## [2.0.0] - 2026-08-21

### Breaking

- `generate --mode dockerfile|host` is replaced by `generate --type`, which
  accepts the specific generatable type (`dockerfile`, `django`, `vite`,
  `astro`, `cakephp`, `laravel`, `php`) instead of the generic `host`.
  `compose` is not a valid `generate --type` value: a Compose file is either
  already present, in which case it is detected automatically, or absent, in
  which case one is created from `--type dockerfile`.
- `run --framework` is renamed to `run --type`, now spanning seven values
  (`compose`, `django`, `vite`, `astro`, `cakephp`, `laravel`, `php`) rather
  than the original three. `--framework` keeps working as a hidden,
  deprecated alias that prints a warning.
- A directory containing both a Compose file and a host framework now errors
  and asks for `--type` instead of silently picking one. Previously it ran
  as a host application.
- The new peer types can make a previously-unambiguous project ambiguous.
  The most common case: a default Laravel 11 scaffold — `laravel/framework`
  and `artisan` alongside the stock `package.json`'s Vite dev script — now
  detects as both `laravel` and `vite` and errors asking for `--type`, where
  1.2.0 silently ran it as `vite`. Any directory carrying markers for more
  than one recognized type needs the same disambiguation.
- `generate` no longer falls back to a host bridge when it cannot detect a
  project type and no `--type` is given; it now errors and asks for `--type`
  explicitly. A `generate --no-input --port N` invocation (for example in a
  CI script) that relied on the implicit `host` default in an unrecognized
  directory now fails instead of writing a host-bridge `compose.yaml`.

### Added

- A single `--type` option now spans every project kind localghost
  recognizes: `compose`, `dockerfile` (generate-only), `django`, `vite`,
  `astro`, `cakephp`, `laravel`, and `php`. `php` detects a generic PHP
  application from `composer.json` or a docroot `index.php` and serves it
  with PHP's built-in server (default port 8080); `dockerfile` turns a bare
  `Dockerfile` into a `compose.yaml`.
- `localghost run` now detects modern and legacy CakePHP applications and
  Laravel applications, using their conventional development servers and
  default ports.
- Type detection searches upward from the working directory to the nearest
  project root, stopping after the first VCS marker (`.git`, `.hg`, `.svn`)
  and never adopting a marker at or above `$HOME`. `.localghost.toml` config
  discovery follows that same upward search once a VCS marker is found, but
  does not walk at all without one — only the invocation directory is a
  candidate, since `[run].command` is arbitrary argv that `run` executes, so
  a config file must be inside a project boundary to be trusted. A stray
  `~/package.json` or a forgotten `~/.localghost.toml` can therefore never
  be mistaken for, or adopted as, a project. The detected root controls the
  default hostname while a type may select a different process working
  directory.
- `--root PATH` (and `[run].root` in `.localghost.toml`) pins the project
  root explicitly instead of relying on the upward search.
- Projects may keep repeatable run settings in a `.localghost.toml` file
  (`type`, `name`, `root`, `port`, `command`, with `{port}` interpolated into
  a configured command), which `localghost generate` can write for you and
  `run` discovers automatically using the bounded config-discovery search
  described above.
- `--detach` and the `localghost manage` command (`list`, `attach`, `stop
  [--all]`, `clean`) run and track applications in the background, including
  Compose sessions; a process that survives `SIGKILL` keeps its session
  record with a reported error rather than being silently forgotten, and an
  unreadable record is reported rather than hidden.
- `run --type compose` (or an auto-detected Compose project) hands the
  project to `docker compose up` behind the hub. Before starting anything it
  checks the project is actually wired to the hub — the `localghost` network
  present, with at least one service carrying `traefik.enable=true` on it —
  and refuses with a message naming what's missing rather than starting
  Compose and printing a public URL that would never route. Setting
  `type = "compose"` in `.localghost.toml` skips this check, since a
  committed config file is the project declaring itself already wired.
- Adopt "the hub" and "a bridge" as the names for the two halves of the
  system in documentation, `--help` text, and console messages: the hub is
  the single machine-wide Traefik container, and a bridge is whatever
  connects one application to it.

### Changed

- Dry-run and run summaries show the detected project root and, when different,
  the application process working directory.

### Fixed

- `localghost down` now also removes the profile-gated `bootstrap` one-shot
  container. It previously stayed behind, so Docker still reported the
  `localghost` Compose project as existing.

## [1.2.0] - 2026-08-17

### Fixed

- A second Ctrl+C while `localghost run` is shutting down no longer dumps a
  `_TerminationSignal` traceback. A repeat Ctrl+C within a 2 second grace
  period is ignored as an accidental double-press; after the grace period it
  force-quits with a clean message. Bridge cleanup is retried if interrupted
  mid-teardown.

### Changed

- `localghost run` now selects the first installed manager in a deterministic
  priority order when multiple JavaScript lockfiles are present;
  `package.json`'s `packageManager` field remains the strict override.
- Vite and Astro host runs now forward dev-server flags correctly through pnpm,
  Yarn, and Bun.
- Repeated HTTPS proxy starts no longer force-recreate the Traefik container;
  Docker Compose now recreates it only when its configuration changes.

## [1.1.0] - 2026-07-29

### Added

- Astro framework detection: `localghost run` now auto-detects Astro projects
  (package.json with a dev script and astro dependency), default port 4321.
- `--framework astro` option for explicit selection.
- Auto-cleanup of stale managed bridge containers on `localghost run`.
- PyPI publish workflow: pushing a `v*` tag builds and deploys via trusted
  publishing (OIDC).

### Fixed

- Host-run bridges now include the `io.localghost.tls-domains` label so the
  Traefik CA plugin issues certificates matching the public project hostname
  instead of the Compose project hash.

### Changed

- Generator Compose-model validation now runs as part of the main pytest suite
  instead of through a separate shell script.

## [1.0.2] - 2026-07-21

### Changed

- Proxy images are now tagged with the Localghost release version, ensuring an
  upgrade builds the bundled proxy and plugin source for that release.
- `localghost --version` now prints only the version number for scripting.

## [1.0.1] - 2026-07-21

### Added

- Consistent terminal feedback for proxy lifecycle, generated configuration, and
  foreground runs, with Rich summaries in interactive terminals and plain text
  for scripts.

### Changed

- Expanded HTTPS integration, troubleshooting, trust-state, and complete-removal
  documentation.

### Fixed

- Trusted HTTPS setup now rolls back partial trust-store changes safely, and
  failed removal preserves the desired HTTPS state.
- HTTPS dashboard URLs redirect correctly to `/dashboard/`.
- Django origin checks honor HTTPS and custom proxy ports.
- Route status is scoped to containers attached to the shared `localghost`
  network.
- The bundled certificate provider avoids unnecessary configuration reloads.
- Integration tests are isolated from the developer's persistent HTTPS state.

## [1.0.0] - 2026-07-20

### Added

- A self-contained Traefik 3.7.7 Compose project bound to loopback.
- The fixed `localghost` shared Docker network.
- An internal dashboard route at `http://traefik.localhost`.
- Primary, secondary, and unlabelled consumer examples.
- Linux integration coverage for routing, isolation, lifecycle, health, and port
  binding behavior.
- Focused architecture, integration, operations, troubleshooting, security, and
  development documentation.
- An optional Click CLI, packaged for `uvx`, which creates or safely extends a
  local override and scaffolds Dockerfile or host-native applications.
- A bundled proxy lifecycle command: `localghost` starts or reconciles the
  proxy, and `localghost down` removes it.
- Optional trusted HTTPS: a locally built pinned Traefik image bundles the
  source-loaded provider, `localghost trust`, `localghost trust --remove`, and
  `localghost trust --status` manage the public root through mkcert, and
  failed/declined setup remains HTTP-only.
- `localghost --status` reports proxy state and routes without reconciling it;
  `localghost trust --status` remains the detailed public-root check.
- Generated and host-run routes include a `websecure` TLS router that becomes
  active after HTTPS is enabled.
- `localghost run`, a fileless foreground Django and Vite host-server workflow
  with an ephemeral, pinned Caddy bridge.

### Changed

- Established Localghost with `localghost` as its PyPI project, executable,
  Python namespace, Docker Compose project, and shared Docker network. No
  compatibility alias is provided for the unreleased earlier names.
- Renamed the HTTP-port override to `LOCALGHOST_HTTP_PORT` and host-bridge
  ownership labels to the `io.localghost` namespace.
- Startup guidance uses the documented `uvx localghost down` command and
  distinguishes ordinary cached execution from an explicit package refresh.
- The generator now rejects cross-service router collisions, unsafe settings in
  unresolved custom overrides, malformed Compose data, and incompatible mode
  options without overwriting files, replacing symlinks, or losing permissions.
