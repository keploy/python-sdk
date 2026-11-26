"""Runs one control-socket case against keploy_agent in its own process.

keploy_agent sets a global tracer and starts a thread when it is imported
under Keploy, so each case runs here, in a child of the test, and ends with
os._exit. The import binds the agent's control socket in the folder
KEPLOY_COVERAGE_DIR names: the test sets it to a folder of the case's own,
never /tmp, where a Keploy-instrumented app on the same machine may be
serving.

argv[1] is the case as JSON, with "sock", the control socket path the import
binds, and one of:
  {"mode": "answers", "steps": [...]}
      Imports keploy_agent, then runs each step on a socketpair through
      keploy_agent._handle. A step is one of:
        {"send": "START t1\\n"}   the bytes sent (surrogateescape); the
                                  answer is recorded
        {"send": null}            the peer closes with nothing sent
        {"silent": true}          nothing sent, the read times out
        {"stub": NAME}            reset_fails, emit_fails, emit_ok, run_raises
  {"mode": "bind_before_ready"}
      Leaves a stale socket file at the path, holds every thread the import
      starts, connects to the control socket as soon as the import returns,
      then lets the threads run and sends START.
  {"mode": "bind_fails"}
      Imports keploy_agent with every socket's listen failing.
  {"mode": "started"}
      Imports keploy_agent and says what it started: tracer, socket, thread.
  {"mode": "live_socket"}
      Listens on the path first, as a live copy would, then imports keploy_agent.
  {"mode": "fork"}
      Imports keploy_agent and app.py, forks a worker as gunicorn does, sends
      START and END to every copy's socket with the worker running pick(1) in
      between, reads both letters, then lets the worker exit.
  {"mode": "letter", "tests": [[id, [n, ...]], ...], "take_slot": bool}
      Listens on the data socket, imports keploy_agent and app.py from the
      case's directory, then for each test runs START, calls pick(n) for each
      n, runs END and reads the letter. take_slot: another tool holds
      sys.monitoring's coverage slot first.
Prints one JSON line on stdout with what it saw.
"""

import json
import os
import socket
import sys
import threading
import time

case = json.loads(sys.argv[1])
out = {}


SOCK = case["sock"]


def import_agent():
    import keploy_agent as ka
    out["sock"] = ka.CONTROL_SOCK
    return ka


def finish():
    srv = getattr(sys.modules.get("keploy_agent"), "_srv", None)
    if srv is not None:
        srv.close()
        try:
            os.remove(SOCK)
        except OSError:
            pass
    sys.stdout.write(json.dumps(out) + "\n")
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


def answers():
    ka = import_agent()

    emitted = []

    def emit_ok(test_id):
        emitted.append(test_id)

    def emit_fails(test_id):
        emitted.append(test_id)
        raise ConnectionRefusedError(111, "no data socket")

    def reset_fails():
        raise RuntimeError("counts not reset")

    def run_raises(cmd):
        raise ValueError("run failed")

    ka._emit = emit_ok
    got = []
    errors = []
    for step in case["steps"]:
        stub = step.get("stub")
        if stub == "reset_fails":
            ka._reset_counts = reset_fails
        elif stub == "emit_fails":
            ka._emit = emit_fails
        elif stub == "emit_ok":
            ka._emit = emit_ok
        elif stub == "run_raises":
            ka._run = run_raises
        elif stub:
            raise SystemExit(f"unknown stub {stub}")
        if stub:
            continue
        peer, conn = socket.socketpair()
        if step.get("silent"):
            conn.settimeout(0.05)
        elif step["send"] is None:
            peer.shutdown(socket.SHUT_WR)
        else:
            peer.sendall(step["send"].encode("utf-8", "surrogateescape"))
        try:
            ka._handle(conn)
        except BaseException as e:
            errors.append(repr(e))
        reply = b""
        while True:
            chunk = peer.recv(256)
            if not chunk:
                break
            reply += chunk
        peer.close()
        got.append(reply.decode())
    out["answers"] = got
    out["errors"] = errors
    out["emitted"] = emitted
    out["current_id"] = ka.current_id


def bind_before_ready():
    # A socket file left by an app that ended: the import replaces it.
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        os.remove(SOCK)
    except FileNotFoundError:
        pass
    stale.bind(SOCK)
    stale.close()
    held = []
    start = threading.Thread.start
    threading.Thread.start = lambda self: held.append(self)
    try:
        ka = import_agent()
    finally:
        threading.Thread.start = start
    c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        c.connect(ka.CONTROL_SOCK)
    except OSError as e:
        out["connect_error"] = repr(e)
        return
    out["held"] = [t.name for t in held]
    for t in held:
        t.start()
    c.settimeout(10)
    c.sendall(b"START t1\n")
    reply = b""
    while True:
        chunk = c.recv(256)
        if not chunk:
            break
        reply += chunk
    c.close()
    out["answer"] = reply.decode()


def bind_fails():
    closed = []
    close = socket.socket.close

    def listen(self, *args):
        raise OSError(98, "Address already in use")

    def record_close(self):
        if self.family == socket.AF_UNIX:
            closed.append(True)
        close(self)

    socket.socket.listen = listen
    socket.socket.close = record_close
    try:
        ka = import_agent()
    except BaseException as e:
        out["import_error"] = repr(e)
        return
    out["closed"] = len(closed)
    out["srv"] = hasattr(ka, "_srv")
    out["threads"] = [t.name for t in threading.enumerate()]


def started():
    ka = import_agent()
    out["tracer"] = ka._monitoring or sys.gettrace() is not None
    out["monitoring"] = ka._monitoring
    out["srv"] = hasattr(ka, "_srv")
    out["sock_file"] = os.path.exists(SOCK)
    out["threads"] = [t.name for t in threading.enumerate()]


def live_socket():
    live = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    live.bind(SOCK)
    live.listen()
    started()
    # The live process still gets what is sent to the path.
    c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    c.connect(SOCK)
    live.settimeout(5)
    live.accept()[0].close()
    c.close()
    out["live_kept"] = True
    out["own_sock"] = sys.modules["keploy_agent"]._sock
    out["pid"] = os.getpid()


def fork():
    import glob
    data = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    data.bind(os.path.join(os.path.dirname(SOCK), "coverage_data.sock"))
    data.listen()
    data.settimeout(5)
    import_agent()
    sys.path.insert(0, os.getcwd())
    import app
    go, done = os.pipe(), os.pipe()
    child = os.fork()
    if child == 0:                       # the worker: runs the test's request
        os.read(go[0], 1)
        app.pick(1)
        os.write(done[1], b"x")
        os.read(go[0], 1)
        import atexit
        atexit._run_exitfuncs()          # what a normal exit runs
        os._exit(0)
    out["child"] = child
    names = lambda: sorted(os.path.basename(p) for p in glob.glob(os.path.join(os.path.dirname(SOCK), "coverage_control*.sock")))
    for _ in range(100):
        if len(names()) == 2:
            break
        time.sleep(0.05)
    out["sockets"] = names()
    out["answers"] = []

    def send(cmd):
        for name in out["sockets"]:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
                c.settimeout(5)
                c.connect(os.path.join(os.path.dirname(SOCK), name))
                c.sendall(cmd)
                out["answers"].append(c.makefile().readline())

    send(b"START t1\n")
    os.write(go[1], b"x")
    os.read(done[0], 1)
    send(b"END t1\n")
    out["lines"] = []
    for _ in out["sockets"]:
        conn = data.accept()[0]
        got = b""
        while chunk := conn.recv(65536):
            got += chunk
        out["lines"].append(sorted(v for vs in json.loads(got)["executedLinesByFile"].values() for v in vs))
    os.write(go[1], b"x")
    os.waitpid(child, 0)
    out["after_exit"] = names()


def letter():
    data = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    data.bind(os.path.join(os.path.dirname(SOCK), "coverage_data.sock"))
    data.listen()
    data.settimeout(5)
    if case.get("take_slot"):
        # Another tool (a debugger, coverage.py) holds sys.monitoring's slot.
        sys.monitoring.use_tool_id(sys.monitoring.COVERAGE_ID, "other")
    ka = import_agent()
    out["monitoring"] = ka._monitoring
    sys.path.insert(0, os.getcwd())
    import app  # loaded at start-up, as an app's code is
    out["end"], out["letters"] = [], []
    for test_id, picks in case["tests"]:
        ka._run(f"START {test_id}")
        for n in picks:
            app.pick(n)
        out["end"].append(ka._run(f"END {test_id}"))
        conn = data.accept()[0]
        got = b""
        while chunk := conn.recv(65536):
            got += chunk
        out["letters"].append(json.loads(got))


try:
    {"answers": answers,
     "bind_before_ready": bind_before_ready,
     "bind_fails": bind_fails,
     "started": started,
     "live_socket": live_socket,
     "letter": letter,
     "fork": fork}[case["mode"]]()
finally:
    finish()
