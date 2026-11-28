"""Live probe for t_9128ece9: who holds the checkout lock, and does the dispatcher read it?

Run: venv/Scripts/python.exe <this file>
"""
from pathlib import Path
import os
import time

from hermes_cli import update_lock

root = Path(r"C:/Users/ninef/AppData/Local/hermes/hermes-agent")

print("== live lock state ==")
lock_path = update_lock.checkout_lock_path(root)
print("checkout_lock_path      :", lock_path)
print("exists                  :", lock_path.exists())
if lock_path.exists():
    body = lock_path.read_bytes()
    st = lock_path.stat()
    print("body                    :", body.decode(errors="replace").splitlines())
    print("mtime                   :", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)))
print("holds_checkout_lock(self):", update_lock.holds_checkout_lock(root))
print("checkout_lock_held(root):", update_lock.checkout_lock_held(root))

marker = update_lock.update_marker_path()
print("update_marker_path      :", marker)
print("marker exists           :", marker.exists())
if marker.exists():
    print("marker body             :", marker.read_bytes()[:400].decode(errors="replace"))
h = update_lock.read_live_update(install_root=root)
print("read_live_update        :", h)
print("update_in_progress      :", update_lock.update_in_progress(root))

print()
print("== dispatcher's own decision (_update_lock_deferral) ==")
import sys
sys.path.insert(0, str(root))
from hermes_cli import kanban_db_dispatch as kbd

print("_update_lock_deferral() :", kbd._update_lock_deferral())

print()
print("== is the body's pid alive? ==")
if lock_path.exists():
    lines = lock_path.read_text(errors="replace").splitlines()
    pid = int(lines[0]) if lines and lines[0].strip().isdigit() else None
    print("pid in file             :", pid)
    if pid:
        alive = None
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.windll.kernel32
            h_proc = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if h_proc:
                code = wintypes.DWORD()
                k32.GetExitCodeProcess(h_proc, ctypes.byref(code))
                k32.CloseHandle(h_proc)
                alive = code.value == 259  # STILL_ACTIVE
        except Exception as exc:
            print("alive probe failed:", exc)
        print("pid alive               :", alive)
