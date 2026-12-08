"""Справжнє Windows-блокування session.json без дозволу на заміну/видалення."""
import ctypes
import json
import os
import sys
import tempfile
import types
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
package = types.ModuleType('fz_lock')
package.__path__ = [str(ROOT)]
sys.modules['fz_lock'] = package
from fz_lock.engine import Session

folder = Path(tempfile.mkdtemp())
s = Session(folder)
first = s.checkpoint()
legacy = folder / 'session.json'
legacy.write_text(json.dumps(Session.read_checkpoint(first)), encoding='utf-8')
if os.name == 'nt':
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    kernel.CreateFileW.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.CreateFileW(str(legacy), 0x80000000, 1, None, 3, 0x80, None)
    assert handle not in (None, ctypes.c_void_p(-1).value)
    try:
        tmp = folder / 'session.tmp'
        tmp.write_text('{}', encoding='utf-8')
        try:
            os.replace(tmp, legacy)
        except PermissionError:
            pass
        else:
            raise AssertionError('Windows не відтворив блокування заміни')
        s.phase = 2
        latest = s.checkpoint()
        assert Session.read_checkpoint(latest)['phase'] == 2
        assert Session.restore(latest).phase == 2
    finally:
        kernel.CloseHandle(handle)
else:
    with patch('fz_lock.engine.os.replace', side_effect=PermissionError('locked')):
        s.phase = 2
        latest = s.checkpoint()

# Повністю записаний попередній стан доступний після обриву нового JSON.
latest.write_text('{"version":', encoding='utf-8')
assert Session.restore(latest).phase == 1
# Контрольна сума відхиляє також синтаксично коректний пошкоджений JSON.
latest.write_text('{"version":1,"phase":9,"_sha256":"wrong"}', encoding='utf-8')
assert Session.restore(latest).phase == 1
s.cleanup_service_json()
assert not Session.checkpoint_files(folder)
print('PASS: actual Windows deny-delete lock, checkpoint save/restore, incomplete/corrupt fallback, cleanup')
