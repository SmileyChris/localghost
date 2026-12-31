"""What the tailnet gateway's image is called, which its sources decide.

CI publishes the image. Docker downloads it when it isn't there yet, or builds it from
the sources in this package when it can't. A checkout with other sources thus never
gets the published image, and an upgrade that leaves them alone leaves the gateway
running.

Run as a script, it prints the name for CI.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

_REPOSITORY = "ghcr.io/smileychris/localghost-tailscale-gateway"
# Tests, and what `go build` and editors leave in a checkout. Anything else counts, as
# building an image for nothing does less harm than running an outdated one.
_IRRELEVANT = re.compile(r"_test\.go$|^localghost-tailscale-gateway$|(^|/)\.")


def image_name(sources: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(sources.rglob("*")):
        name = path.relative_to(sources).as_posix()
        if path.is_file() and not _IRRELEVANT.search(name):
            content = path.read_bytes()
            digest.update(f"{name} {len(content)}\n".encode() + content)
    return f"{_REPOSITORY}:{digest.hexdigest()[:12]}"


if __name__ == "__main__":
    print(image_name(Path(__file__).parent / "tailscale_gateway"))
