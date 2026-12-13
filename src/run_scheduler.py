import signal
import threading
from scheduler import start_scheduler, stop_scheduler

if __name__ == "__main__":
    stopped = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stopped.set())
    start_scheduler()
    try:
        stopped.wait()
    finally:
        stop_scheduler()
