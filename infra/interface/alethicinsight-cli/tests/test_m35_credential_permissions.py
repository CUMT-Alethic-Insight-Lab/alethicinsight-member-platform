import json
import os
from pathlib import Path
import stat
import time
import types

import pytest


from alethicinsight_cli import credentials
from alethicinsight_cli.client import CliError


BASE = "https://example.com/recruitment"


def security_state(path):
    if os.name != "nt":
        info = path.stat()
        return info.st_uid, stat.S_IMODE(info.st_mode)
    from alethicinsight_cli import _winacl
    return _winacl.descriptor(path)


def make_public(path, directory=False):
    if os.name != "nt":
        path.chmod(0o755 if directory else 0o644)
        return
    # Build the negative fixture with an extra reader at creation. Some managed
    # filesystems ignore later DACL updates, even when the write reports success.
    from alethicinsight_cli import _winacl
    original = path.with_name("private-original")
    path.rename(original)
    with pytest.MonkeyPatch.context() as patch:
        private = _winacl._private_descriptor
        patch.setattr(_winacl, "_private_descriptor", lambda d: private(d) + "(A;;FR;;;WD)")
        if directory:
            _winacl.create_directory(path)
            for child in original.iterdir():
                child.rename(path / child.name)
        else:
            fd, temporary = _winacl.create_temporary(path.parent)
            with os.fdopen(fd, "wb") as stream:
                stream.write(original.read_bytes())
            temporary.rename(path)
    assert "(A;;FR;;;WD)" in security_state(path)


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("directory", [False, True])
def test_load_rejects_public_credentials_without_reading_or_repairing(tmp_path, monkeypatch, legacy, directory):
    monkeypatch.delenv("ALETHICINSIGHT_CONFIG_DIR", raising=False)
    monkeypatch.delenv("ALETHIC_CONFIG_DIR", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    store = credentials.CredentialStore()
    path = store.legacy_path if legacy else store.path
    with monkeypatch.context() as config:
        config.setenv("ALETHICINSIGHT_CONFIG_DIR", str(path.parent))
        credentials.CredentialStore().save(BASE, {"token": "test-only-token", "expires_at": time.time() + 300, "scopes": []})
    assert store.load(BASE)["token"] == "test-only-token"
    insecure = path.parent if directory else path
    make_public(insecure, directory=directory)
    before = security_state(insecure)
    monkeypatch.setattr(Path, "read_text", lambda *a, **kw: pytest.fail("must reject before reading token"))
    monkeypatch.setattr(credentials, "private_path", lambda *a, **kw: pytest.fail("load must not repair ACLs"))
    with pytest.raises(CliError) as exc:
        store.load(BASE)
    assert exc.value.payload["error"]["code"] == "AUTH_REQUIRED"
    assert "auth login" in str(exc.value)
    assert security_state(insecure) == before


@pytest.mark.parametrize("kind", ["hardlink", "barrier", "reparse", "parent-reparse"])
def test_unsafe_metadata_blocks_store_before_io(tmp_path, monkeypatch, kind):
    monkeypatch.setenv("ALETHICINSIGHT_CONFIG_DIR", str(tmp_path / "private"))
    store = credentials.CredentialStore()
    store.save(BASE, {"token": "test-only-token", "expires_at": time.time() + 300, "scopes": []})
    store.block_path.touch()
    original = Path.lstat
    target = {"hardlink": store.path, "barrier": store.block_path,
              "reparse": store.directory, "parent-reparse": tmp_path}[kind]

    def metadata(path):
        info = original(path)
        if path == target:
            return types.SimpleNamespace(st_mode=info.st_mode, st_nlink=2,
                                         st_file_attributes=0x400 if "reparse" in kind else 0)
        return info

    monkeypatch.setattr(Path, "lstat", metadata)
    monkeypatch.setattr(Path, "read_text", lambda *a, **kw: pytest.fail("unsafe read"))
    monkeypatch.setattr(credentials, "private_path", lambda *a, **kw: pytest.fail("unsafe write"))
    with pytest.raises(CliError):
        store.load(BASE)
    with pytest.raises(CliError):
        store.save(BASE, {"token": "new-token", "expires_at": time.time() + 300, "scopes": []})
    with pytest.raises(CliError):
        store.delete()
    assert store.path.exists()



def test_public_fallback_barrier_is_not_a_credential(tmp_path, monkeypatch):
    monkeypatch.setenv("ALETHICINSIGHT_CONFIG_DIR", str(tmp_path / "config"))
    store = credentials.CredentialStore()
    store.save(BASE, {"token": "test-only-token", "expires_at": time.time() + 300, "scopes": []})
    store.block_path.write_text("Legacy credential fallback disabled.\n")
    make_public(store.block_path)
    assert store.load(BASE)["token"] == "test-only-token"


def test_linked_fallback_barrier_is_rejected(tmp_path, monkeypatch, hardlink):
    monkeypatch.setenv("ALETHICINSIGHT_CONFIG_DIR", str(tmp_path / "config"))
    store = credentials.CredentialStore()
    store.save(BASE, {"token": "test-only-token", "expires_at": time.time() + 300, "scopes": []})
    target = tmp_path / "marker"
    target.write_text("Legacy credential fallback disabled.\n")
    hardlink(target, store.block_path)
    with pytest.raises(CliError):
        store.load(BASE)


@pytest.mark.parametrize("uid,mode,accepted", [(123, 0o600, True), (123, 0o700, True),
                                               (456, 0o600, False), (123, 0o640, False),
                                               (123, 0o604, False), (123, 0o711, False)])
def test_posix_verifies_owner_and_group_other_bits(monkeypatch, uid, mode, accepted):
    path = types.SimpleNamespace(stat=lambda: types.SimpleNamespace(st_uid=uid, st_mode=mode))
    monkeypatch.setattr(credentials, "safe_path", lambda *a, **kw: path)
    monkeypatch.setattr(credentials, "os", types.SimpleNamespace(name="posix", getuid=lambda: 123))
    if accepted:
        credentials.verify_private_path(path)
    else:
        with pytest.raises(OSError):
            credentials.verify_private_path(path)


def test_load_acl_inspection_failure_requires_login(tmp_path, monkeypatch):
    monkeypatch.setenv("ALETHICINSIGHT_CONFIG_DIR", str(tmp_path / "config"))
    store = credentials.CredentialStore()
    store.save(BASE, {"token": "test-only-token", "expires_at": time.time() + 300, "scopes": []})

    def fail(*args, **kwargs):
        raise OSError("ACL inspection failed")

    monkeypatch.setattr(credentials, "verify_private_path", fail)
    with pytest.raises(CliError) as exc:
        store.load(BASE)
    assert exc.value.payload["error"]["code"] == "AUTH_REQUIRED"


def test_stage_must_be_private_before_write(tmp_path, monkeypatch):
    monkeypatch.setenv("ALETHICINSIGHT_CONFIG_DIR", str(tmp_path / "private"))
    store = credentials.CredentialStore()
    store.save(BASE, {"token": "existing", "expires_at": time.time() + 300, "scopes": []})
    before = store.path.read_bytes()
    original = credentials.verify_private_path
    checked = []

    def inspect(path, directory=False):
        if path.name.startswith("credentials-"):
            checked.append(path.stat().st_size)
            raise OSError("ACL rejected")
        original(path, directory)

    monkeypatch.setattr(credentials, "verify_private_path", inspect)
    with pytest.raises(CliError) as exc:
        store.save(BASE, {"token": "replacement", "expires_at": time.time() + 300, "scopes": []})
    assert exc.value.payload["error"]["code"] == "CREDENTIAL_STORAGE_FAILED"
    assert checked == [0]
    assert list(store.directory.iterdir()) == [store.path]
    assert store.path.read_bytes() == before


@pytest.mark.parametrize("foreign_owner", [False, True])
def test_existing_directory_never_trusts_write_success(tmp_path, monkeypatch, foreign_owner):
    import alethicinsight_cli

    sid = "S-1-5-21-123"
    owner = "S-1-5-21-456" if foreign_owner else sid
    attempts = []
    backend = types.SimpleNamespace(current_sid=lambda: sid, sddl_sid=lambda value: value,
                                    restrict_empty_directory=attempts.append,
                                    descriptor=lambda _: f"O:{owner}D:P(A;;FA;;;SY)(A;;FA;;;{sid})")
    monkeypatch.setattr(alethicinsight_cli, "_winacl", backend, raising=False)
    with pytest.raises(OSError, match="Unsafe final"):
        credentials.windows_private_path(tmp_path, directory=True, secure=True)
    assert attempts == ([] if foreign_owner else [tmp_path])


@pytest.mark.parametrize("numeric,alias", [
    ("S-1-5-18", "SY"),
    ("S-1-5-19", "LS"),
    ("S-1-5-20", "NS"),
])
def test_windows_verifies_aliased_user_sid(tmp_path, monkeypatch, numeric, alias):
    import alethicinsight_cli

    if os.name == "nt":
        from alethicinsight_cli import _winacl
    else:
        _winacl = types.SimpleNamespace(sddl_sid=lambda _: alias)
        monkeypatch.setattr(alethicinsight_cli, "_winacl", _winacl, raising=False)
    monkeypatch.setattr(_winacl, "current_sid", lambda: numeric, raising=False)
    monkeypatch.setattr(_winacl, "descriptor", lambda _: f"O:{alias}D:P(A;;FA;;;{alias})", raising=False)
    credentials.windows_private_path(tmp_path)
