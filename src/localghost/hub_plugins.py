"""The hub's Traefik plugins, as a Compose file that puts them into its container.

Traefik runs its plugins from source, so the hub needs them each time Docker starts it.
By then this package can be gone: an upgrade replaces it, and `uvx` only keeps it in a
cache. So the hub doesn't mount them.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

# What Traefik and the bootstrap read. The rest is for `go test`, or an editor's.
_SUFFIXES = {".go", ".sh", ".yml"}


def compose_file(package: Path, service: str) -> str:
    """Return the file that goes on top of the ones that define the service."""
    files = {
        path.relative_to(package).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(package.rglob("*"))
        if path.suffix in _SUFFIXES
        and path.is_file()
        and not path.name.endswith("_test.go")
    }
    # Compose replaces a container when its definition changed. That doesn't include
    # what is in a config, so a label stands for it.
    digest = hashlib.sha256(json.dumps(files).encode()).hexdigest()
    targets, contents = [], {}
    for number, (name, text) in enumerate(files.items()):
        source = f"plugin-{number}"
        targets.append({"source": source, "target": f"/plugins-local/{name}"})
        # Compose would read a `$` as the start of a variable.
        contents[source] = {"content": text.replace("$", "$$")}
    labels = {"io.localghost.plugins": digest[:12]}
    return json.dumps(
        {
            "services": {service: {"labels": labels, "configs": targets}},
            "configs": contents,
        },
        ensure_ascii=False,
    )
