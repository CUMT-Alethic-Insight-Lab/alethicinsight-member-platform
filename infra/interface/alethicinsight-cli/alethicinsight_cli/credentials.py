import datetime
import json
import math
import os
from pathlib import Path
import stat
import tempfile
import time
from contextlib import contextmanager

from .client import CliError, normalize_base


def expiry_timestamp(value):
    try:
        if isinstance(value, bool):
            raise ValueError()
        if isinstance(value, (int, float)):
            result = float(value)
        else:
            parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                raise ValueError()
            result = parsed.timestamp()
        if not math.isfinite(result):
            raise ValueError()
        return result
    except (TypeError, ValueError, AttributeError, OverflowError):
        raise auth_required() from None


def auth_required():
    return CliError("AUTH_REQUIRED", "Credentials are missing, invalid or expired; run alethicinsight-cli auth login.", 3)


def safe_path(path, directory=False):
    path = Path(path).absolute()
    if ".." in path.parts or (os.name == "nt" and (str(path).startswith("\\\\") or any(":" in p for p in path.parts[1:]))):
        raise OSError("Unsafe credential path")
    for item in (path, *path.parents):
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise OSError("Linked credential path")
        if item == path and not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
            raise OSError("Unexpected credential path type")
        if item == path and not directory and info.st_nlink != 1:
            raise OSError("Hard-linked credential file")
    return path


def _private_descriptor(actual, sid, directory):
    # Compare the full owner and protected DACL. AI is a control flag, not an
    # inherited access rule. An inherited ACE (ID) is never accepted.
    if not sid or not sid.startswith("S-1-"):
        return False
    return any(
        actual == f"O:{sid}D:{control}(A;{flags};FA;;;{sid})"
        for control in ("P", "PAI")
        for flags in (("", "OICI") if directory else ("",))
    )


def windows_private_path(path, directory=False, secure=False):
    from . import _winacl

    sid = _winacl.current_sid()
    actual = _winacl.descriptor(path)
    if _private_descriptor(actual, sid, directory):
        return
    if secure and directory and actual.startswith(f"O:{sid}D:") and not any(path.iterdir()):
        _winacl.restrict_empty_directory(path)
        if _private_descriptor(_winacl.descriptor(path), sid, directory):
            return
    raise OSError("Unsafe final credential ACL")


def verify_private_path(path, directory=False):
    path = safe_path(path, directory=directory)
    if os.name == "nt":
        windows_private_path(path, directory=directory)
    else:
        info = path.stat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise OSError("Unsafe credential permissions")


def private_path(path, directory=False):
    if os.name == "nt":
        windows_private_path(path, directory=directory, secure=True)
    else:
        path.chmod(0o700 if directory else 0o600)


class CredentialStore:
    def __init__(self):
        override = os.environ.get("ALETHICINSIGHT_CONFIG_DIR", os.environ.get("ALETHIC_CONFIG_DIR"))
        root = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) if os.name == "nt" else Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
        self.directory = Path(override) if override is not None else root / ("AlethicInsight" if os.name == "nt" else "alethicinsight")
        self.legacy_path = None if override is not None else root / ("Alethic" if os.name == "nt" else "alethic") / "credentials.json"
        self.path = self.directory / "credentials.json"
        self.block_path = self.directory / "legacy-disabled"

    def load(self, base):
        try:
            safe_path(self.directory, directory=True)
            path = safe_path(self.path)
            safe_path(self.block_path)
            if not path.exists() and not self.block_path.exists() and self.legacy_path is not None:
                path = safe_path(self.legacy_path)
            verify_private_path(path.parent, directory=True)
            verify_private_path(path)
            value = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(value, dict) or normalize_base(value.get("base_url")) != normalize_base(base):
                raise ValueError()
            if not isinstance(value.get("token"), str) or not value["token"] or any(ord(c) < 33 or ord(c) > 126 for c in value["token"]):
                raise ValueError()
            if not isinstance(value.get("scopes"), list) or not all(isinstance(s, str) for s in value["scopes"]):
                raise ValueError()
            if expiry_timestamp(value.get("expires_at")) <= time.time():
                raise ValueError()
            return value
        except (OSError, ValueError, TypeError, CliError):
            raise auth_required() from None

    def prepare(self):
        """Check the store before requesting a grant, then again before writing."""
        try:
            directory = safe_path(self.directory, directory=True)
            if directory in (Path.home().absolute(), Path.cwd().absolute(), directory.parent):
                raise OSError("Credential directory must be dedicated")
            safe_path(self.path)
            safe_path(self.block_path)
            if not directory.exists():
                directory.parent.mkdir(parents=True, exist_ok=True)
                if os.name == "nt":
                    from . import _winacl
                    _winacl.create_directory(directory)
                else:
                    directory.mkdir(mode=0o700)
            safe_path(directory, directory=True)
            if any(item.name not in {"credentials.json", "legacy-disabled"} for item in directory.iterdir()):
                raise OSError("Credential directory is not dedicated")
            private_path(directory, directory=True)
            verify_private_path(directory, directory=True)
        except OSError:
            raise CliError("CREDENTIAL_STORAGE_FAILED",
                           "Cannot secure the credential directory. Set ALETHICINSIGHT_CONFIG_DIR "
                           "to a new, dedicated path under a private folder.", 5) from None

    @contextmanager
    def _staged(self, content):
        self.prepare()
        try:
            if os.name == "nt":
                from . import _winacl
                fd, temporary = _winacl.create_temporary(self.directory)
            else:
                fd, name = tempfile.mkstemp(prefix="credentials-", dir=self.directory)
                temporary = Path(name)
            try:
                with os.fdopen(fd, "wb") as stream:
                    if os.name != "nt":
                        os.fchmod(stream.fileno(), 0o600)
                    verify_private_path(temporary)
                    stream.write(content.encode("utf-8"))
                yield temporary
            finally:
                temporary.unlink(missing_ok=True)
        except OSError:
            raise CliError("CREDENTIAL_STORAGE_FAILED", "Could not secure local credentials; no token was printed.", 5) from None

    def check_writable(self):
        with self._staged(""):
            pass

    def _write(self, path, content):
        with self._staged(content) as temporary:
            safe_path(path)
            os.replace(temporary, path)
            try:
                verify_private_path(path)
            except OSError:
                safe_path(path).unlink(missing_ok=True)
                raise

    def save(self, base, value):
        token = value.get("token")
        scopes = value.get("scopes")
        if not isinstance(token, str) or not token or any(ord(c) < 33 or ord(c) > 126 for c in token) or not isinstance(scopes, list) or not all(isinstance(s, str) for s in scopes):
            raise CliError("API_UNAVAILABLE", "Token exchange returned invalid credentials.", 5)
        if expiry_timestamp(value.get("expires_at")) <= time.time():
            raise auth_required()
        self._write(self.path, json.dumps({"base_url": normalize_base(base), "token": token, "expires_at": value["expires_at"], "scopes": scopes}))

    def delete(self):
        self._write(self.block_path, "Legacy credential fallback disabled.\n")
        try:
            safe_path(self.path).unlink(missing_ok=True)
        except OSError:
            raise CliError("CREDENTIAL_STORAGE_FAILED", "Could not delete local credentials.", 5) from None
