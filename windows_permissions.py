"""Create and validate Windows files that only the owning account can access."""

import ctypes
from ctypes import wintypes
from functools import lru_cache
import os

import windows_files as fs


advapi = ctypes.WinDLL("advapi32", use_last_error=True)
pointer = wintypes.LPVOID
out_pointer = ctypes.POINTER(pointer)


class SecurityAttributes(ctypes.Structure):
    _fields_ = (("length", wintypes.DWORD), ("descriptor", pointer), ("inherit", wintypes.BOOL))


def bind(library, name, result, *args):
    function = getattr(library, name)
    function.argtypes = args
    function.restype = result
    return function


current_process = bind(fs.kernel, "GetCurrentProcess", wintypes.HANDLE)
free = bind(fs.kernel, "LocalFree", pointer, pointer)
open_token = bind(advapi, "OpenProcessToken", wintypes.BOOL,
                  wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
token_information = bind(advapi, "GetTokenInformation", wintypes.BOOL, wintypes.HANDLE,
                         ctypes.c_int, pointer, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
sid_string = bind(advapi, "ConvertSidToStringSidW", wintypes.BOOL, pointer, out_pointer)
descriptor_from_sddl = bind(advapi, "ConvertStringSecurityDescriptorToSecurityDescriptorW", wintypes.BOOL,
                            wintypes.LPCWSTR, wintypes.DWORD, out_pointer, ctypes.POINTER(wintypes.DWORD))
security_info = bind(advapi, "GetSecurityInfo", wintypes.DWORD, wintypes.HANDLE, ctypes.c_int, wintypes.DWORD,
                     out_pointer, out_pointer, out_pointer, out_pointer, out_pointer)
acl_info = bind(advapi, "GetAclInformation", wintypes.BOOL, pointer, pointer, wintypes.DWORD, ctypes.c_int)
get_ace = bind(advapi, "GetAce", wintypes.BOOL, pointer, wintypes.DWORD, out_pointer)
same_sid = bind(advapi, "EqualSid", wintypes.BOOL, pointer, pointer)


def check(result):
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())


@lru_cache(maxsize=1)
def account_sid():
    token = wintypes.HANDLE()
    check(open_token(current_process(), 8, ctypes.byref(token)))  # TOKEN_QUERY.
    try:
        length = wintypes.DWORD()
        token_information(token, 1, None, 0, ctypes.byref(length))  # TokenUser size.
        buffer = ctypes.create_string_buffer(length.value)
        check(token_information(token, 1, buffer, length, ctypes.byref(length)))
        sid = ctypes.cast(buffer, out_pointer)[0]
        output = pointer()
        check(sid_string(sid, ctypes.byref(output)))
        try:
            return ctypes.wstring_at(output)
        finally:
            free(output)
    finally:
        fs.close_handle(token)


def verify_private(handle):
    owner, acl, descriptor = pointer(), pointer(), pointer()
    error = security_info(handle, 1, 5, ctypes.byref(owner), None, ctypes.byref(acl), None,
                          ctypes.byref(descriptor))  # SE_FILE_OBJECT, OWNER | DACL.
    if error:
        raise ctypes.WinError(error)
    try:
        if acl and owner:
            details = (wintypes.DWORD * 3)()  # ACL_SIZE_INFORMATION.
            check(acl_info(acl, details, ctypes.sizeof(details), 2))
            if details[0] == 1:
                ace = pointer()
                check(get_ace(acl, 0, ctypes.byref(ace)))
                entry_type = ctypes.c_ubyte.from_address(ace.value).value
                if entry_type == 0 and same_sid(owner, ace.value + 8):  # ACCESS_ALLOWED_ACE.SidStart.
                    return
        raise ValueError("The plugin credential key must have an owner-only access list")
    finally:
        free(descriptor)


def open_private(path, *, create=False):
    if create:
        owner = account_sid()
        descriptor = pointer()
        check(descriptor_from_sddl(f"O:{owner}D:P(A;;FA;;;{owner})", 1, ctypes.byref(descriptor), None))
        try:
            attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)
            handle = fs.open_handle(path, fs.GENERIC_READ | fs.GENERIC_WRITE, fs.CREATE_NEW, directory=False,
                                    share=fs.FILE_SHARE_READ, security=ctypes.byref(attributes))
        finally:
            free(descriptor)
    else:
        handle = fs.open_handle(path, fs.GENERIC_READ, fs.OPEN_EXISTING, directory=False)
    try:
        verify_private(handle)
    except BaseException:
        fs.close_handle(handle)
        raise
    return fs.descriptor(handle, os.O_WRONLY if create else os.O_RDONLY)
