"""Exercise the Windows ACL parser on any OS with real binary SID/ACE layout.

Run with python3 -B tests/test_windows_owner.py from the workspace. Use
WB_WINFS_SOURCE to point at an earlier or newly unpacked winfs.py.
"""
import ast
import ctypes as c
import os
import runpy
from pathlib import Path
import struct
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = Path(os.environ.get('WB_WINFS_SOURCE', ROOT/'windows/app/winfs.py'))
TREE = ast.parse(SOURCE.read_bytes(), str(SOURCE))
MODULE = runpy.run_path(str(SOURCE))


def acl_program():
    # winfs defines the policy inside its Windows guard. On Mac, load just
    # the policy without initializing any Windows DLLs.
    access = next(n for n in ast.walk(TREE) if isinstance(n, ast.FunctionDef) and n.name == '_access')
    return compile(ast.Module(body=[access], type_ignores=[]), str(SOURCE), 'exec')


ACL_PROGRAM = acl_program()


def sid(authority, *values):
    return bytes((1, len(values))) + authority.to_bytes(6, 'big') + struct.pack('<' + 'I' * len(values), *values)


USER = sid(5, 21, 100, 200, 300, 1000)
OTHER = sid(5, 21, 100, 200, 300, 1001)
SYSTEM = sid(5, 18)
ADMINS = sid(5, 32, 544)
OWNER_RIGHTS = sid(3, 4)
EVERYONE = sid(1, 0)
WELL_KNOWN = {1: EVERYONE, 3: sid(3, 0), 22: SYSTEM, 26: ADMINS, 71: OWNER_RIGHTS}
FULL, READ, WRITE = 0x1f01ff, 0x120089, 0x120116
INHERITED, INHERIT_ONLY, CHILDREN = 0x10, 0x08, 0x03


def sid_bytes(ptr):
    if not ptr:
        raise PermissionError('null SID')
    return c.string_at(ptr, 8 + c.string_at(ptr, 2)[1] * 4)


def allow(who, mask=FULL, flags=0, kind=0):
    return struct.pack('<BBHI', kind, flags, 8+len(who), mask) + who


class OwnerRights(unittest.TestCase):
    def check_acl(self, *entries, owner=USER, private=True, no_dacl=False):
        # ACL is a contiguous header and an array of variable-length ACEs.
        size = 8 + sum(map(len, entries))
        acl = c.create_string_buffer(struct.pack('<BBHHH', 2, 0, size, len(entries), 0) + b''.join(entries))
        owner_buf = c.create_string_buffer(owner)
        freed = []

        def sec(h, objtype, mask, sid_out, group, acl_out, sacl, security_out):
            self.assertEqual((objtype, mask), (1, 5))
            sid_out._obj.value = c.addressof(owner_buf)
            if not no_dacl:
                acl_out._obj.value = c.addressof(acl)
            security_out._obj.value = 123
            return 0

        def ace(handle, index, ptr):
            self.assertEqual(handle.value, c.addressof(acl))
            self.assertLess(index, len(entries))
            ptr._obj.value = handle.value + 8 + sum(map(len, entries[:index]))
            return True

        scope = dict(MODULE, c=c, w=SimpleNamespace(WORD=c.c_uint16), _P=c.c_void_p,
                     _D=c.c_uint32, _USER=USER, _getsec=sec, _getace=ace,
                     _wellknown=lambda p,k: sid_bytes(p) == WELL_KNOWN.get(k),
                     _check=self.assertTrue, _freesec=lambda p: freed.append(p.value),
                     _sid_bytes=sid_bytes, _WIN=True, os=os, Path=Path)
        exec(ACL_PROGRAM, scope)
        try:
            scope['_access'](99, private)
        finally:
            self.assertEqual(freed, [123])

    def test_owner_rights_on_private_directory(self):
        self.check_acl(*(allow(who, FULL, CHILDREN) for who in (ADMINS, SYSTEM, OWNER_RIGHTS)))

    def test_owner_rights_on_inherited_file(self):
        self.check_acl(*(allow(who, FULL, INHERITED) for who in (SYSTEM, ADMINS, OWNER_RIGHTS)))

    def test_account_system_and_administrators(self):
        self.check_acl(*(allow(who) for who in (USER, SYSTEM, ADMINS)))

    def test_owner_still_must_match(self):
        for owner in (OTHER, ADMINS, SYSTEM, OWNER_RIGHTS):
            with self.subTest(owner=owner), self.assertRaisesRegex(PermissionError, 'WB-ACL-OWNER'):
                self.check_acl(allow(OWNER_RIGHTS), allow(USER), owner=owner)

    def test_null_dacl(self):
        with self.assertRaisesRegex(PermissionError, 'WB-ACL-NULL'):
            self.check_acl(no_dacl=True)

    def test_inherited_read_only_project(self):
        self.check_acl(allow(USER), allow(OTHER, READ, INHERITED), private=False)

    def test_inherited_read_disallowed_in_private_store(self):
        with self.assertRaisesRegex(PermissionError, 'WB-ACL-READ'):
            self.check_acl(allow(USER), allow(OTHER, READ, INHERITED))

    def test_third_party_writable_invalidates_owner_grant(self):
        for who in (OTHER, EVERYONE, sid(3, 0), sid(3, 1), sid(3, 4, 1)):
            for mask in (WRITE, FULL, 0x40000, 0x10000000):
                with self.subTest(who=who, mask=mask), self.assertRaisesRegex(PermissionError, 'WB-ACL-WRITE'):
                    self.check_acl(allow(OWNER_RIGHTS), allow(who, mask, INHERITED), private=False)

    def test_inherit_only_does_not_grant_on_current_object(self):
        self.check_acl(allow(USER), allow(OTHER, FULL, INHERIT_ONLY | CHILDREN))

    def test_unknown_ace_type_fails_closed(self):
        with self.assertRaisesRegex(PermissionError, 'WB-ACL-ACE'):
            self.check_acl(allow(USER), allow(OTHER, kind=5))

if __name__ == '__main__':
    unittest.main(verbosity=2)
