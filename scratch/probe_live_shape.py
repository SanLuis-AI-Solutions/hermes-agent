"""Is the live update marker right now held by a kanban WORKER run (this one)?"""
from hermes_cli import update_lock

m = update_lock.update_marker_path()
print("marker path:", m)
print("marker exists:", m.exists())
if m.exists():
    print("marker body:", m.read_text().replace("\n", "|"))
h = update_lock.read_live_update()
print("read_live_update:", None if h is None else h.pid)
print("checkout_lock_held:", update_lock.checkout_lock_held(None))
if h is not None and h.pid:
    try:
        import psutil
        print("holder cmdline:", " ".join(psutil.Process(h.pid).cmdline())[:200])
    except Exception as exc:
        print("cmdline unreadable:", exc)
