"""Read only the mushroom site's cookies from regular macOS Chrome profiles.

No browser automation, cookie/keychain mutation, credential logging or credential
files. The Safe Storage secret stays local to the decrypt call. Keychain access
is deliberately on demand, after finding a candidate website session.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import pwd
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7


HOST = "mushroom.pimiayy.com"
LOGIN_URL = f"https://{HOST}/login"
_DOMAINS = (HOST, f".{HOST}", "pimiayy.com", ".pimiayy.com")


class ChromeSessionError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class BrowserUser:
    home: Path
    username: str

    def command(self, args: list[str]) -> list[str]:
        # The dev server runs as root; Chrome and Keychain belong to its caller.
        if os.geteuid() == 0 and self.username != "root":
            return ["/usr/bin/sudo", "-H", "-u", self.username, *args]
        return args


def browser_user() -> BrowserUser:
    if os.geteuid() == 0:
        original = os.environ.get("SUDO_USER")
        if not original or original == "root":
            raise ChromeSessionError("browser_unavailable")
        entry = pwd.getpwnam(original)
    else:
        entry = pwd.getpwuid(os.getuid())
    return BrowserUser(Path(entry.pw_dir), entry.pw_name)


class ChromeSessionReader:
    def __init__(self, user: BrowserUser | None = None):
        self._user = user

    @property
    def user(self) -> BrowserUser:
        return self._user or browser_user()

    @property
    def profile_root(self) -> Path:
        return self.user.home / "Library/Application Support/Google/Chrome"

    def chrome_app(self) -> Path:
        if sys.platform != "darwin":
            raise ChromeSessionError("unsupported_platform")
        for path in (
            Path("/Applications/Google Chrome.app"),
            self.user.home / "Applications/Google Chrome.app",
        ):
            if path.is_dir():
                return path
        raise ChromeSessionError("chrome_missing")

    def open_login(self) -> None:
        app = self.chrome_app()
        try:
            result = subprocess.run(
                self.user.command(["/usr/bin/open", "-a", str(app), LOGIN_URL]),
                capture_output=True, timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise ChromeSessionError("browser_unavailable") from None
        if result.returncode:
            raise ChromeSessionError("browser_unavailable")

    def _profile_paths(self) -> list[Path]:
        root = self.profile_root
        if not root.is_dir():
            return []
        try:
            profiles = sorted(
                (p for p in root.iterdir()
                 if p.name == "Default" or p.name.startswith("Profile ")),
                key=lambda p: (p.name != "Default", p.name),
            )
            paths = []
            for profile in profiles:
                if profile.is_symlink() or not profile.is_dir():
                    continue
                # Chromium versions use either layout. Prefer Network/Cookies.
                for path in (profile / "Network/Cookies", profile / "Cookies"):
                    if path.is_file() and not path.is_symlink():
                        paths.append(path)
                        break
            return paths
        except OSError:
            raise ChromeSessionError("browser_unavailable") from None

    @staticmethod
    def _read_rows(path: Path) -> tuple[int, list[tuple]]:
        try:
            db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
            try:
                version = int(db.execute(
                    "SELECT value FROM meta WHERE key='version'"
                ).fetchone()[0])
                placeholders = ",".join("?" for _ in _DOMAINS)
                rows = db.execute(
                    "SELECT host_key,name,value,encrypted_value,expires_utc "
                    f"FROM cookies WHERE host_key IN ({placeholders}) "
                    "AND name IN ('session','mvid')",
                    _DOMAINS,
                ).fetchall()
            finally:
                db.close()
        except (sqlite3.Error, OSError, TypeError, ValueError):
            raise ChromeSessionError("browser_unavailable") from None
        # Chromium microseconds since 1601; zero means a session cookie.
        now = (time.time() + 11644473600) * 1_000_000
        return version, [r[:4] for r in rows if not r[4] or r[4] > now]

    def _key(self) -> bytes:
        try:
            result = subprocess.run(
                self.user.command([
                    "/usr/bin/security", "find-generic-password", "-w",
                    "-a", "Chrome", "-s", "Chrome Safe Storage",
                ]), capture_output=True, timeout=90,
            )
        except subprocess.TimeoutExpired:
            raise ChromeSessionError("keychain_timeout") from None
        except OSError:
            raise ChromeSessionError("keychain_denied") from None
        if result.returncode or not result.stdout:
            raise ChromeSessionError("keychain_denied")
        return hashlib.pbkdf2_hmac(
            "sha1", result.stdout.rstrip(b"\r\n"), b"saltysalt", 1003, 16,
        )

    @staticmethod
    def _decrypt(domain: str, value: str, encrypted: bytes, version: int, key: bytes) -> str:
        if value:
            return value
        if not encrypted.startswith(b"v10"):
            raise ChromeSessionError("cookie_error")
        try:
            decryptor = Cipher(algorithms.AES(key), modes.CBC(b" " * 16)).decryptor()
            padded = decryptor.update(encrypted[3:]) + decryptor.finalize()
            unpadder = PKCS7(128).unpadder()
            plain = unpadder.update(padded) + unpadder.finalize()
            if version >= 24:
                if plain[:32] != hashlib.sha256(domain.encode()).digest():
                    raise ChromeSessionError("cookie_error")
                plain = plain[32:]
            return plain.decode("utf-8")
        except (ValueError, UnicodeError):
            raise ChromeSessionError("cookie_error") from None

    def candidates(self):
        """Yield per-profile cookies; never combine identities across profiles."""
        self.chrome_app()
        key = None
        failure = None
        yielded = False
        for path in self._profile_paths():
            try:
                version, rows = self._read_rows(path)
                if not any(r[1] == "session" for r in rows):
                    continue
                if any(not row[2] for row in rows) and key is None:
                    key = self._key()
                cookies = {
                    name: self._decrypt(domain, value, encrypted, version, key or b"")
                    for domain, name, value, encrypted in rows
                }
                if cookies.get("session"):
                    yielded = True
                    yield cookies
            except ChromeSessionError as exc:
                if exc.code in ("keychain_denied", "keychain_timeout"):
                    raise
                failure = exc
        if not yielded and failure:
            raise failure
