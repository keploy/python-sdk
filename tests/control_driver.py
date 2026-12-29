"""Runs one control-socket case against keploy_agent in its own process.

keploy_agent sets a global tracer and starts a non-daemon thread when it is
imported, so each case runs here, in a child of the test, and ends with
os._exit. The import binds the agent's control socket: here at the case's own
path (import_agent), never /tmp/coverage_control.sock, which a
Keploy-instrumented app on the same machine may be serving.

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
  {"mode": "coverage_files"}
      Runs real and in-memory code, then captures the emitter's JSON.
Prints one JSON line on stdout with what it saw.
"""

import json
import os
import socket
import sys
import threading

case = json.loads(sys.argv[1])
out = {}


SOCK = case["sock"]

# The line of keploy_agent that names its control socket.
SOCK_LINE = 'CONTROL_SOCK = "/tmp/coverage_control.sock"'


def import_agent():
    """Imports keploy_agent as an app does, from its source with SOCK_LINE
    alone changed to name SOCK, so the import binds SOCK."""
    import importlib.util

    spec = importlib.util.find_spec("keploy_agent")
    src = spec.loader.get_source("keploy_agent")
    if src.count(SOCK_LINE) != 1:
        raise SystemExit(f"keploy_agent does not have the line {SOCK_LINE!r} once")
    src = src.replace(SOCK_LINE, f"CONTROL_SOCK = {SOCK!r}")
    ka = importlib.util.module_from_spec(spec)
    sys.modules["keploy_agent"] = ka
    exec(compile(src, spec.origin, "exec"), ka.__dict__)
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

    class FailingTracer:
        def results(self):
            raise RuntimeError("counts not reset")

    def run_raises(cmd):
        raise ValueError("run failed")

    ka._emit = emit_ok
    got = []
    errors = []
    for step in case["steps"]:
        stub = step.get("stub")
        if stub == "reset_fails":
            ka._tracer = FailingTracer()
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


def coverage_files():
    """Run code from a real source file and from an in-memory filename."""
    ka = import_agent()
    ka._tracer.results().counts.clear()
    source = os.path.join(os.getcwd(), "app.py")
    code = "value = 1\nvalue += 1\n"
    with open(source, "w") as f:
        f.write(code)
    globals_ = {"__file__": source}
    exec(compile(code, source, "exec"), globals_)
    exec(compile(code, "<string>", "exec"), globals_)
    # The emitter's payload is the behavior under test. Freeze the trace
    # and capture the outgoing JSON without needing a second Unix server.
    sys.settrace(None)
    threading.settrace(None)

    class Transport:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def connect(self, path):
            pass
        def sendall(self, data):
            out["coverage"] = json.loads(data)

    original_socket = ka.socket.socket
    ka.socket.socket = lambda *args: Transport()
    try:
        ka._emit("test_coverage")
    finally:
        ka.socket.socket = original_socket


try:
    {"answers": answers,
     "bind_before_ready": bind_before_ready,
     "bind_fails": bind_fails,
     "coverage_files": coverage_files}[case["mode"]]()
finally:
    finish()
