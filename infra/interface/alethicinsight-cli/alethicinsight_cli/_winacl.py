"""Owner-only Windows storage. No subprocess, shell profile or optional packages."""

from contextlib import contextmanager
import ctypes as ct
from ctypes.wintypes import BOOL, DWORD, HANDLE, LPCWSTR, LPVOID
import msvcrt
import os
import secrets


class _SecurityAttributes(ct.Structure):
    _fields_ = [("length", DWORD), ("descriptor", LPVOID), ("inherit", BOOL)]


def _bind(dll, name, result, *args):
    func = getattr(dll, name)
    func.argtypes = args
    func.restype = result
    return func


_kernel = ct.WinDLL("kernel32", use_last_error=True)
_advapi = ct.WinDLL("advapi32", use_last_error=True)
_out = ct.POINTER(LPVOID)
_attrs = ct.POINTER(_SecurityAttributes)
_free = _bind(_kernel, "LocalFree", LPVOID, LPVOID)
_close = _bind(_kernel, "CloseHandle", BOOL, HANDLE)
_mkdir = _bind(_kernel, "CreateDirectoryW", BOOL, LPCWSTR, _attrs)
_create = _bind(_kernel, "CreateFileW", HANDLE, LPCWSTR, DWORD, DWORD, _attrs, DWORD, DWORD, HANDLE)
_open_token = _bind(_advapi, "OpenProcessToken", BOOL, HANDLE, DWORD, _out)
_token_info = _bind(_advapi, "GetTokenInformation", BOOL, HANDLE, DWORD, LPVOID, DWORD, ct.POINTER(DWORD))
_sid_text = _bind(_advapi, "ConvertSidToStringSidW", BOOL, LPVOID, _out)
_parse = _bind(_advapi, "ConvertStringSecurityDescriptorToSecurityDescriptorW", BOOL,
               LPCWSTR, DWORD, _out, LPVOID)
_format = _bind(_advapi, "ConvertSecurityDescriptorToStringSecurityDescriptorW", BOOL,
                LPVOID, DWORD, DWORD, _out, LPVOID)
_read = _bind(_advapi, "GetNamedSecurityInfoW", DWORD, LPCWSTR, DWORD, DWORD, _out, _out, _out, _out, _out)
_dacl = _bind(_advapi, "GetSecurityDescriptorDacl", BOOL, LPVOID, ct.POINTER(BOOL), _out, ct.POINTER(BOOL))
_set = _bind(_advapi, "SetNamedSecurityInfoW", DWORD, LPCWSTR, DWORD, DWORD, LPVOID, LPVOID, LPVOID, LPVOID)

_FILE_OBJECT = 1
_OWNER = 0x01
_OWNER_DACL = _OWNER | 0x04
_PROTECTED_DACL = 0x80000000 | 0x04
_TOKEN_QUERY = 8
_TOKEN_USER = 1
_CURRENT_PROCESS = HANDLE(-1)
_CREATE_NEW = 1
_GENERIC_WRITE = 0x40000000
_FILE_ATTRIBUTE_NORMAL = 0x80


def _check(success):
    if not success:
        raise ct.WinError(ct.get_last_error())


def _take_string(pointer):
    try:
        return ct.wstring_at(pointer)
    finally:
        _free(pointer)


def _descriptor_text(sd, information):
    result = LPVOID()
    _check(_format(sd, 1, information, ct.byref(result), None))
    return _take_string(result)


def current_sid():
    token = HANDLE()
    _check(_open_token(_CURRENT_PROCESS, _TOKEN_QUERY, ct.byref(token)))
    try:
        length = DWORD()
        _token_info(token, _TOKEN_USER, None, 0, ct.byref(length))
        if ct.get_last_error() != 122 or length.value < ct.sizeof(LPVOID):  # ERROR_INSUFFICIENT_BUFFER
            raise OSError("Cannot query Windows user")
        info = ct.create_string_buffer(length.value)
        _check(_token_info(token, _TOKEN_USER, info, length, ct.byref(length)))
        # TOKEN_USER starts with SID_AND_ATTRIBUTES.Sid, valid while info lives.
        result = LPVOID()
        _check(_sid_text(LPVOID.from_buffer(info), ct.byref(result)))
        return _take_string(result)
    finally:
        _close(token)


def descriptor(path):
    owner, acl, sd = LPVOID(), LPVOID(), LPVOID()
    error = _read(str(path), _FILE_OBJECT, _OWNER_DACL, ct.byref(owner), None,
                  ct.byref(acl), None, ct.byref(sd))
    if error:
        raise ct.WinError(error)
    try:
        return _descriptor_text(sd, _OWNER_DACL)
    finally:
        _free(sd)


@contextmanager
def _security(sddl):
    sd = LPVOID()
    _check(_parse(sddl, 1, ct.byref(sd), None))
    try:
        yield _SecurityAttributes(ct.sizeof(_SecurityAttributes), sd, False)
    finally:
        _free(sd)


def sddl_sid(sid):
    """Use the same Windows SID spelling as a returned descriptor."""
    with _security(f"O:{sid}") as attrs:
        return _descriptor_text(attrs.descriptor, _OWNER).removeprefix("O:")


def _private_descriptor(directory):
    sid = current_sid()
    flags = "OICI" if directory else ""
    return f"O:{sid}D:P(A;{flags};FA;;;{sid})"


def create_directory(path):
    with _security(_private_descriptor(True)) as attrs:
        _check(_mkdir(str(path), ct.byref(attrs)))


def restrict_empty_directory(path):
    """Only called for an existing, empty, dedicated directory owned by this user."""
    with _security(_private_descriptor(True)) as attrs:
        present, defaulted, acl = BOOL(), BOOL(), LPVOID()
        _check(_dacl(attrs.descriptor, ct.byref(present), ct.byref(acl), ct.byref(defaulted)))
        if not present or not acl:
            raise OSError("Missing private DACL")
        error = _set(str(path), _FILE_OBJECT, _PROTECTED_DACL, None, None, acl, None)
        if error:
            raise ct.WinError(error)


def create_temporary(directory):
    """CREATE_NEW, no sharing. Transfer the handle to the Python file descriptor."""
    path = directory / ("credentials-" + secrets.token_hex(16))
    with _security(_private_descriptor(False)) as attrs:
        handle = _create(str(path), _GENERIC_WRITE, 0, ct.byref(attrs), _CREATE_NEW,
                         _FILE_ATTRIBUTE_NORMAL, None)
        _check(handle != HANDLE(-1).value)
    try:
        return msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY), path
    except BaseException:
        _close(handle)
        path.unlink(missing_ok=True)
        raise
