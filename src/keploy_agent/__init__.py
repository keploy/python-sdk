"""
Keploy Python agent – per-test trace under Keploy only, std-lib filtered.
"""

from __future__ import annotations
import os, sys, json, time, socket, errno, threading, logging, trace, atexit
import sysconfig, site, pathlib
from typing import Dict, Tuple

# ------------------------------------------------ configuration
# Keploy sets KEPLOY_COVERAGE_DIR when it runs the app (k8s-proxy in a replay
# pod, the CLI in `keploy test`): the folder its agent and this one share the
# sockets in. Not set, the app is not under Keploy and this agent does nothing.
COVERAGE_DIR = os.getenv("KEPLOY_COVERAGE_DIR", "").strip()
CONTROL_SOCK = os.path.join(COVERAGE_DIR, "coverage_control.sock")
DATA_SOCK    = os.path.join(COVERAGE_DIR, "coverage_data.sock")

APP_ROOT  = pathlib.Path(os.getenv("KEPLOY_APP_SOURCE_DIR", os.getcwd())).resolve()
AGENT_DIR = pathlib.Path(__file__).parent.resolve()
STDLIB    = pathlib.Path(sysconfig.get_paths()["stdlib"]).resolve()
SITE_PKGS = [pathlib.Path(p).resolve() for p in site.getsitepackages()]

# Its own logger: the app's log setup is left as the app made it.
_stderr = logging.StreamHandler()
_stderr.setFormatter(logging.Formatter('[Keploy Agent] %(asctime)s - %(message)s'))
log = logging.getLogger("keploy_agent")
log.addHandler(_stderr); log.setLevel(logging.INFO); log.propagate = False

# ------------------------------------------------ line tracer
# Started with the control socket, at the end of this file. On Python 3.12+
# sys.monitoring calls _on_line once for a line, which then costs nothing more
# (DISABLE) until the next START turns every line back on. Older Pythons, or a
# monitoring slot another tool (a debugger, coverage.py) holds, use the trace
# module, which runs on every line the app runs, in every thread.
_tracer = trace.Trace(count=1, trace=0)
_mon = getattr(sys, "monitoring", None)
_monitoring = False                         # sys.monitoring is the tracer
_lines: set[tuple[str, int]] = set()        # lines run since START (monitoring)

def _on_line(code, line):
    _lines.add((code.co_filename, line))
    return _mon.DISABLE

def _use_monitoring() -> bool:
    """Take sys.monitoring's coverage slot; False if there is none or it is taken."""
    if _mon is None:
        return False
    try:
        _mon.use_tool_id(_mon.COVERAGE_ID, "keploy")
    except ValueError:
        return False
    _mon.register_callback(_mon.COVERAGE_ID, _mon.events.LINE, _on_line)
    return True

def _reset_counts():
    """Start from 0 lines run. Cleared first, then switched on: a line run in
    between is counted when it runs again."""
    if _monitoring:
        _lines.clear()
        _mon.set_events(_mon.COVERAGE_ID, _mon.events.LINE)
        _mon.restart_events()
    else:
        _tracer.results().counts.clear()

# ------------------------------------------------ agent state
lock            = threading.Lock()
current_id      = None                      # active test-case id
baseline_counts: Dict[Tuple[str, int], int] = {}  # empty after clear
baseline_tids: set[int] = set()


# ------------------------------------------------ helpers
def _copy_counts_once() -> dict[tuple[str, int], int]:
    while True:
        try:
            if _monitoring: return dict.fromkeys(_lines, 1)
            return dict(_tracer.results().counts)
        except RuntimeError:  continue            # mutated – retry

def _stable_snapshot(max_wait: float = .5) -> dict[tuple[str, int], int]:
    start = time.time(); snap = _copy_counts_once()
    while True:
        time.sleep(0.07)
        snap2 = _copy_counts_once()
        if snap2 == snap or (time.time() - start) >= max_wait:
            return snap2
        snap = snap2

# The agent's answers on the control socket: one line for every command it
# reads, written before it closes the connection. ACK says it took the
# command: it reset the counts for a START, or sent the test's coverage for an
# END. IGNORED says it read the command and did not take it. proto=2 says this
# agent answers every command it reads, so Keploy can read a close with no
# answer as a command not taken: on macOS a connection closed with the command
# unread gives Keploy no error, only the close.
REPLY_TAKEN   = b"ACK proto=2\n"
REPLY_IGNORED = b"IGNORED proto=2\n"

def _is_app_file(raw: str, p: pathlib.Path) -> bool:
    # Code with no file of its own (<string> from exec or a namedtuple,
    # <frozen ...>, <stdin>) is not the app's, though its name, read as a
    # path, is in the app's directory.
    if raw.startswith("<"):             return False
    if p.is_relative_to(AGENT_DIR):     return False
    if p.is_relative_to(STDLIB):        return False
    if any(p.is_relative_to(sp) for sp in SITE_PKGS): return False
    return p.is_relative_to(APP_ROOT)

def _diff(after: Dict, before: Dict):
    for key, hits in after.items():
        if hits > before.get(key, 0):
            yield key

def _emit(test_id: str):
    after = _stable_snapshot()
    data  = {}
    for (raw, line) in _diff(after, baseline_counts):
        p = pathlib.Path(raw).resolve()
        if _is_app_file(raw, p):
            data.setdefault(str(p), []).append(line)

    payload = json.dumps({"id": test_id,
                          "executedLinesByFile": data},
                         separators=(",", ":")).encode()

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.connect(DATA_SOCK); s.sendall(payload)

    log.info(f"[{test_id}] sent {len(data)} file(s) / "
             f"{sum(len(v) for v in data.values())} line(s)")

# ------------------------------------------------ per-connection handler
def _run(cmd: str) -> bool:
    """Run one command ("START id", "END id") and say whether it was taken."""
    global current_id, baseline_counts, baseline_tids
    action, sep, test_id = cmd.partition(" ")
    if not sep:
        log.warning(f"Invalid command: {cmd!r}")
        return False

    with lock:
        if action == "START":
            log.info(f"START {test_id}")
            try:
                _reset_counts()                     # start from 0 hits
            except Exception as e:
                # Counts not reset would hold the lines of the tests before
                # this one: the START is not taken, and its END is ignored.
                current_id = None
                log.error(f"[{test_id}] could not reset the counts: {e}",
                          exc_info=True)
                return False
            baseline_counts = {}                    # diff against empty dict
            baseline_tids = _current_tids()         # remember threads
            current_id = test_id
            return True

        if action == "END":
            log.info(f"END   {test_id}")
            if test_id != current_id:
                log.warning(f"END {test_id} does not match the test "
                            f"started ({current_id}): no coverage sent")
                return False
            try:
                _wait_for_worker_exit(baseline_tids)
                time.sleep(0.02)
                _emit(test_id)
            except Exception as e:
                log.error(f"[{test_id}] could not send the coverage: {e}",
                          exc_info=True)
                return False
            finally:
                current_id = None
            return True

        log.warning(f"Unknown command: {action}")
        return False

def _handle(conn: socket.socket):
    """Read one command, run it, and answer it before the close."""
    fp = conn.makefile("r", errors="replace")
    try:
        try:
            raw = fp.readline()
        except OSError as e:
            log.warning(f"Could not read a command: {e}")
            return
        if not raw: return                          # closed with no command
        cmd = raw.strip()
        try:
            taken = _run(cmd)
        except Exception as e:
            log.error(f"Handler error: {e}", exc_info=True); taken = False
        try: conn.sendall(REPLY_TAKEN if taken else REPLY_IGNORED)
        except OSError as e:
            log.warning(f"Could not answer {cmd!r}: {e}")
    finally:
        try: fp.close(); conn.close()
        except Exception: pass

# ------------------------------------------------ control server
def _bind(path: str) -> socket.socket:
    """Bind and listen on the control socket at path. A file left by a process
    that ended is replaced; one a live process listens on is not taken."""
    if os.path.exists(path):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            if probe.connect_ex(path) == 0:
                raise OSError(errno.EADDRINUSE, "a live process listens on it")
        os.remove(path)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(path); srv.listen()
    except BaseException:
        srv.close(); raise
    return srv

def _server(srv: socket.socket):
    try:
        while True:
            c, _ = srv.accept()
            threading.Thread(target=_handle, args=(c,), daemon=True).start()
    finally:
        srv.close()

# An app may run several copies (gunicorn's or uvicorn's workers), each with
# its own counts, so each copy owns a control socket, as the Node SDK's do:
# the first takes coverage_control.sock, which every Keploy calls, the others
# coverage_control-<pid>.sock, which Keploy's agent finds there too, then that
# with a random part (two containers' copies can have one pid).
def _serve():
    """Open this copy's control socket and take Keploy's commands on a thread
    that does not keep the program alive."""
    global _srv, _sock, _owner
    own = os.path.join(COVERAGE_DIR, f"coverage_control-{os.getpid()}")
    for path in (CONTROL_SOCK, own + ".sock", f"{own}-{os.urandom(4).hex()}.sock"):
        try:
            _srv = _bind(path)
            break
        except OSError as e:
            if e.errno != errno.EADDRINUSE:
                raise
    else:
        raise OSError(errno.EADDRINUSE, "a live process listens on every name")
    _sock, _owner = path, os.getpid()
    threading.Thread(target=_server, args=(_srv,), daemon=True,
                     name="KeployControlServer").start()
    log.info(f"Keploy control server at {_sock}")

def _after_fork():
    """A forked copy (gunicorn forks its workers from one process) has the
    parent's counts but none of its threads: it starts afresh, with a control
    socket of its own."""
    global lock, current_id, baseline_counts, baseline_tids
    lock, current_id, baseline_counts, baseline_tids = threading.Lock(), None, {}, set()
    _srv.close()                                # the parent's
    _lines.clear(); _tracer.results().counts.clear()
    try:
        _serve()
    except OSError as e:
        log.error(f"Could not start the Keploy control server in {COVERAGE_DIR}: {e}")

def _remove_socket():
    """At exit, this copy's control socket goes (not one a forked copy inherited)."""
    if _owner == os.getpid():
        try: os.remove(_sock)
        except OSError: pass


# ---------------------------------------------------------------- thread helper
def _current_tids() -> set[int]:
    return {t.ident for t in threading.enumerate() if t.ident is not None}

def _wait_for_worker_exit(baseline: set[int], timeout: float = 1.0):
    """Block until no extra threads (vs. baseline) remain, or timeout."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _current_tids() <= baseline:       # no extra threads left
            return
        time.sleep(0.02)                      # wait 20 ms and retry


# ------------------------------------------------ start
# The control socket is bound here, before this import returns, so it is
# there before the app can say it is ready: bound on a thread, the bind could
# come after the app's port, and the first test's START then found no one
# listening and its coverage was lost. A socket that cannot be bound is said,
# and the app runs on without coverage and without the tracer: no one could
# ask for its lines. Not under Keploy, nothing starts.
if COVERAGE_DIR:
    try:
        _serve()
    except OSError as e:
        log.error(f"Could not start the Keploy control server in "
                  f"{COVERAGE_DIR}: {e}")
    else:
        _monitoring = _use_monitoring()
        if _monitoring:
            log.info("Line tracer: sys.monitoring, each line once per test, from the first START")
        else:
            sys.settrace(_tracer.globaltrace)           # main thread
            threading.settrace(_tracer.globaltrace)     # all future threads
            log.info("Global tracer started for every thread")
        os.register_at_fork(after_in_child=_after_fork)
        atexit.register(_remove_socket)
        log.info("Keploy agent ready (clean start per test)")
