"""Host-trust support for the optional local HTTPS proxy."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from .feedback import COMMAND


class TrustError(RuntimeError):
    """The public root could not be installed or removed safely."""


@dataclass(frozen=True)
class PublicCertificate:
    pem: bytes
    fingerprint: str

    @classmethod
    def parse(cls, value: bytes) -> PublicCertificate:
        import ssl

        try:
            text = value.decode("ascii")
        except UnicodeDecodeError as exc:
            raise TrustError("certificate PEM must be ASCII") from exc
        if "PRIVATE KEY" in text:
            raise TrustError("private-key material is forbidden")
        begin = "-----BEGIN CERTIFICATE-----"
        end = "-----END CERTIFICATE-----"
        if text.count(begin) != 1 or text.count(end) != 1:
            raise TrustError("expected exactly one public CERTIFICATE PEM block")
        prefix, body = text.split(begin, 1)
        certificate_body, suffix = body.split(end, 1)
        if prefix.strip() or suffix.strip() or not certificate_body.strip():
            raise TrustError("expected exactly one public CERTIFICATE PEM block")
        canonical = f"{begin}{certificate_body}{end}\n"
        try:
            der = ssl.PEM_cert_to_DER_cert(canonical)
        except ValueError as exc:
            raise TrustError("invalid X.509 certificate PEM") from exc
        return cls(
            pem=canonical.encode("ascii"),
            fingerprint="SHA256:" + hashlib.sha256(der).hexdigest().upper(),
        )

    @classmethod
    def parse_first(cls, value: bytes) -> PublicCertificate | None:
        """Parse only the first certificate PEM block, ignoring extras.

        Useful when a tool like ``certutil`` may return multiple
        certificates that share a subject DN.
        """
        try:
            text = value.decode("ascii")
        except UnicodeDecodeError:
            return None
        begin = "-----BEGIN CERTIFICATE-----"
        end = "-----END CERTIFICATE-----"
        if begin not in text or end not in text:
            return None
        start = text.index(begin)
        finish = text.index(end, start) + len(end)
        try:
            return cls.parse(text[start:finish].encode("ascii"))
        except TrustError:
            return None


def require_mkcert(which: Callable[[str], str | None] = shutil.which) -> str:
    """Find mkcert, or explain that trust cannot change without it."""
    executable = which("mkcert")
    if executable is None:
        raise TrustError(
            "mkcert is unavailable; install mkcert, then run this command again."
        )
    return executable


class MkcertInstaller:
    """Ask mkcert to manage only the exported public root."""

    def __init__(
        self,
        certificate_path: Path,
        *,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        which: Callable[[str], str | None] = shutil.which,
    ) -> None:
        self.certificate_path = certificate_path
        self.runner = runner
        self.which = which

    def _run(self, action: str) -> None:
        import tempfile

        executable = require_mkcert(self.which)
        # mkcert does not accept a certificate path: it always reads the exact
        # filename CAROOT/rootCA.pem. Stage only the selected public root so
        # another managed authority in the same state directory cannot be
        # installed or removed by mistake.
        with tempfile.TemporaryDirectory(prefix="localghost-mkcert-") as directory:
            staged_root = Path(directory) / "rootCA.pem"
            staged_root.write_bytes(self.certificate_path.read_bytes())
            result = self.runner(
                [executable, action],
                check=False,
                capture_output=True,
                text=True,
                env={
                    **os.environ,
                    "CAROOT": directory,
                    "TRUST_STORES": "system,nss",
                },
            )
        if result.returncode:
            detail = (
                result.stderr or result.stdout or "mkcert returned a non-zero status"
            ).strip()
            raise TrustError(f"mkcert {action} failed: {detail}")

    def install(self, *, force: bool = False) -> None:
        """Install the public root into system and NSS trust stores.

        When *force* is true a best-effort uninstall runs first so that a
        rotated root CA (same subject, different key) replaces the old one.
        """
        PublicCertificate.parse(self.certificate_path.read_bytes())
        if force:
            with suppress(TrustError):
                self.uninstall()
        self._run("-install")

    def uninstall(self) -> None:
        PublicCertificate.parse(self.certificate_path.read_bytes())
        self._run("-uninstall")


class ZenNssInstaller:
    """Install into Zen profiles, which mkcert does not discover reliably.

    Nicknames carry the authority's scope — its DNS suffix — so the
    ``.localhost`` root and a tailnet root can be trusted at the same time.
    Each authority only ever sweeps its own scope.
    """

    prefix = "localghost-"

    def __init__(
        self,
        certificate_path: Path,
        *,
        scope: str = "localhost",
        home: Path | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        which: Callable[[str], str | None] = shutil.which,
    ) -> None:
        self.certificate_path = certificate_path
        self.scope = scope
        self.home = home or Path.home()
        self.runner = runner
        self.which = which

    def _profiles(self) -> list[Path]:
        database_files = (self.home / ".config" / "zen").glob("*/cert9.db")
        return sorted(path.parent for path in database_files)

    @property
    def _scoped_prefix(self) -> str:
        return f"{self.prefix}{self.scope}-"

    def _digest(self, certificate: PublicCertificate) -> str:
        return certificate.fingerprint.removeprefix("SHA256:")[:16]

    def _nickname(self, certificate: PublicCertificate) -> str:
        return self._scoped_prefix + self._digest(certificate)

    def _unscoped_nickname(self, certificate: PublicCertificate) -> str:
        """Return the nickname used before authorities carried a scope."""
        return self.prefix + self._digest(certificate)

    _digest_pattern = re.compile(r"[0-9A-F]{16}")

    def _nickname_scope(self, nickname: str) -> str | None:
        """The scope a managed nickname encodes; None when unscoped.

        Scopes may contain dashes, so the digest anchors the parse: a plain
        prefix match would let scope ``my`` claim ``my-net`` nicknames.
        """
        remainder = nickname[len(self.prefix) :]
        scope, dash, digest = remainder.rpartition("-")
        if dash and scope and self._digest_pattern.fullmatch(digest):
            return scope
        return None

    def _is_unscoped(self, nickname: str) -> bool:
        return bool(
            self._digest_pattern.fullmatch(nickname[len(self.prefix) :])
        )

    def _certutil(self) -> str | None:
        return self.which("certutil")

    def _inspect(self, executable: str, profile: Path, nickname: str) -> str | None:
        result = self.runner(
            [executable, "-L", "-d", f"sql:{profile}", "-n", nickname, "-a"],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode:
            return None
        found = PublicCertificate.parse_first(result.stdout.encode("ascii"))
        return found.fingerprint if found else None

    def _stale_nicknames(
        self, executable: str, profile: Path, keep: str, superseded: str
    ) -> list[str]:
        """Return this scope's superseded nicknames in *profile*.

        Another scope's roots are left alone. Unscoped nicknames predate
        tailnet hosting, so they belong to the ``.localhost`` authority; any
        other scope claims only the unscoped name of its own certificate.
        """
        result = self.runner(
            [executable, "-L", "-d", f"sql:{profile}"],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode:
            return []
        stale: list[str] = []
        for line in result.stdout.splitlines():
            nickname = line.strip().split()[0] if line.strip() else ""
            if not nickname.startswith(self.prefix) or nickname == keep:
                continue
            if self._nickname_scope(nickname) == self.scope or (
                self._is_unscoped(nickname)
                and (self.scope == "localhost" or nickname == superseded)
            ):
                stale.append(nickname)
        return stale

    def install(self) -> None:
        profiles = self._profiles()
        if not profiles:
            return
        executable = self._certutil()
        if executable is None:
            raise TrustError(
                "Zen profile found but certutil is unavailable; install nss tools, "
                f"then run `{COMMAND} trust install` again."
            )
        certificate = PublicCertificate.parse(self.certificate_path.read_bytes())
        nickname = self._nickname(certificate)
        unscoped = self._unscoped_nickname(certificate)
        for profile in profiles:
            for stale in self._stale_nicknames(
                executable, profile, nickname, unscoped
            ):
                self.runner(
                    [executable, "-D", "-d", f"sql:{profile}", "-n", stale],
                    check=False,
                    capture_output=True,
                    text=True,
                )
            found = self._inspect(executable, profile, nickname)
            if found == certificate.fingerprint:
                continue
            if found is not None:
                raise TrustError(f"Zen NSS nickname collision in {profile}; unchanged")
            result = self.runner(
                [
                    executable,
                    "-A",
                    "-d",
                    f"sql:{profile}",
                    "-n",
                    nickname,
                    "-t",
                    "C,,",
                    "-i",
                    str(self.certificate_path),
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            if (
                result.returncode
                or self._inspect(executable, profile, nickname)
                != certificate.fingerprint
            ):
                raise TrustError(f"Zen NSS installation failed for {profile}")

    def uninstall(self) -> None:
        if not self.certificate_path.exists():
            return
        executable = self._certutil()
        if executable is None:
            return
        certificate = PublicCertificate.parse(self.certificate_path.read_bytes())
        nicknames = (
            self._nickname(certificate),
            self._unscoped_nickname(certificate),
        )
        for profile in self._profiles():
            for nickname in nicknames:
                if self._inspect(executable, profile, nickname) is None:
                    continue
                result = self.runner(
                    [executable, "-D", "-d", f"sql:{profile}", "-n", nickname],
                    check=False,
                    capture_output=True,
                    text=True,
                )
                if (
                    result.returncode
                    or self._inspect(executable, profile, nickname) is not None
                ):
                    raise TrustError(f"Zen NSS removal failed for {profile}")
