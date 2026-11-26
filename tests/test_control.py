"""Rows for keploy_agent's control socket: it is bound before the import
returns, and every command read gets one answer line before the close."""

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
DRIVER = ROOT / "tests" / "control_driver.py"

TAKEN = "ACK proto=2\n"
IGNORED = "IGNORED proto=2\n"


def agent_env(coverage_dir):
    """The child's environment: keploy_agent from src, and the Keploy folder
    (KEPLOY_COVERAGE_DIR) set to coverage_dir, or unset when it is None."""
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    env.pop("KEPLOY_APP_SOURCE_DIR", None)
    env.pop("KEPLOY_COVERAGE_DIR", None)
    if coverage_dir is not None:
        env["KEPLOY_COVERAGE_DIR"] = coverage_dir
    return env


def run_case(case, tmp_path, under_keploy=True):
    """Run one case in a child process; return what it saw and its log.

    The child's import binds the control socket in a directory of this case's
    own, never /tmp/coverage_control.sock, which a Keploy-instrumented app on
    the same machine may be serving. The directory is a short one: a Unix
    socket path is limited to about 100 bytes, which tmp_path can pass."""
    sock_dir = tempfile.mkdtemp(prefix="kc")
    sock = os.path.join(sock_dir, "coverage_control.sock")
    env = agent_env(sock_dir if under_keploy else None)
    try:
        # subprocess.run kills the child if it outlives the timeout.
        p = subprocess.run(
            [sys.executable, str(DRIVER), json.dumps(dict(case, sock=sock))],
            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60,
        )
    finally:
        shutil.rmtree(sock_dir, ignore_errors=True)
    assert p.returncode == 0, p.stderr
    lines = p.stdout.strip().splitlines()
    assert lines, p.stderr
    got = json.loads(lines[-1])
    if under_keploy:
        assert got.get("sock") == sock, p.stderr
    return got, p.stderr


def send(cmd):
    return {"send": cmd}


ANSWER_ROWS = {
    "a START then its END are taken": (
        [send("START t1\n"), send("END t1\n")],
        [TAKEN, TAKEN], ["t1"], None),
    "an END with no START is ignored": (
        [send("END t1\n")],
        [IGNORED], [], None),
    "an END for another test is ignored and keeps the started test": (
        [send("START t1\n"), send("END t2\n"), send("END t1\n")],
        [TAKEN, IGNORED, TAKEN], ["t1"], None),
    "a START with no id is ignored": (
        [send("START\n")],
        [IGNORED], [], None),
    "a blank line is ignored": (
        [send("\n")],
        [IGNORED], [], None),
    "an unknown command is ignored": (
        [send("PING t1\n")],
        [IGNORED], [], None),
    # Sent as the bytes 0xff 0xfe, which are not UTF-8.
    "bytes that are not text are a command that is ignored": (
        [send("\udcff\udcfe\n")],
        [IGNORED], [], None),
    "a START whose counts were not reset is ignored, and clears the test before it": (
        [send("START t1\n"), {"stub": "reset_fails"}, send("START t2\n"),
         send("END t1\n"), send("END t2\n")],
        [TAKEN, IGNORED, IGNORED, IGNORED], [], None),
    "an END whose coverage was not sent is ignored, and still ends the test": (
        [send("START t1\n"), {"stub": "emit_fails"}, send("END t1\n"),
         {"stub": "emit_ok"}, send("END t1\n")],
        [TAKEN, IGNORED, IGNORED], ["t1"], None),
    "a command that raises is ignored": (
        [{"stub": "run_raises"}, send("START t1\n")],
        [IGNORED], [], None),
    "a close with no command gets no answer": (
        [{"send": None}],
        [""], [], None),
    "a START is taken and leaves the test started": (
        [send("START t1\n")],
        [TAKEN], [], "t1"),
}


@pytest.mark.parametrize("name", sorted(ANSWER_ROWS))
def test_answers(name, tmp_path):
    steps, answers, emitted, current = ANSWER_ROWS[name]
    got, log = run_case({"mode": "answers", "steps": steps}, tmp_path)
    assert got["errors"] == [], log
    assert got["answers"] == answers, log
    assert got["emitted"] == emitted, log
    assert got["current_id"] == current, log


def test_a_read_that_fails_gets_no_answer_and_is_said(tmp_path):
    got, log = run_case({"mode": "answers", "steps": [{"silent": True}]},
                        tmp_path)
    assert got["errors"] == [], log
    assert got["answers"] == [""], log
    assert "Could not read a command" in log


def test_socket_is_bound_when_the_import_returns(tmp_path):
    # Every thread the import starts is held, so only what the import itself
    # did is there when it returns: the app binds its port right after. A
    # socket file an earlier app left at the path is replaced.
    got, log = run_case({"mode": "bind_before_ready"}, tmp_path)
    assert "connect_error" not in got, log
    assert got["held"] == ["KeployControlServer"], log
    assert got["answer"] == TAKEN, log


def test_a_socket_that_cannot_be_bound_is_said_and_the_import_goes_on(tmp_path):
    got, log = run_case({"mode": "bind_fails"}, tmp_path)
    assert "import_error" not in got, log
    assert got["closed"] == 3, log  # one for each name it tried
    assert got["srv"] is False, log
    assert "KeployControlServer" not in got["threads"], log
    assert "Could not start the Keploy control server" in log
    assert "Keploy agent ready" not in log


def test_not_under_keploy_nothing_starts(tmp_path):
    # Production: no KEPLOY_COVERAGE_DIR, so no tracer slows the app, and no
    # socket or thread is made.
    got, log = run_case({"mode": "started"}, tmp_path, under_keploy=False)
    assert got["tracer"] is False, log
    assert got["srv"] is False, log
    assert "KeployControlServer" not in got["threads"], log
    assert log == ""


def test_under_keploy_the_tracer_socket_and_thread_start(tmp_path):
    got, log = run_case({"mode": "started"}, tmp_path)
    assert got["tracer"] is True, log
    assert got["srv"] is True, log
    assert got["sock_file"] is True, log
    assert "KeployControlServer" in got["threads"], log


def test_a_socket_a_live_process_listens_on_is_not_taken(tmp_path):
    # Another copy of the app must not take the socket the first copy's agent
    # listens on: it takes one named after its own pid, which Keploy's agent
    # calls too.
    got, log = run_case({"mode": "live_socket"}, tmp_path)
    assert got["live_kept"] is True, log
    assert got["srv"] is True, log
    assert got["tracer"] is True, log
    assert pathlib.Path(got["own_sock"]).name == f"coverage_control-{got['pid']}.sock", log


def test_a_forked_copy_answers_on_its_own_socket(tmp_path):
    # gunicorn loads the app once and forks its workers: each worker has its
    # own counts and none of the parent's threads. Keploy calls every copy;
    # the copy that ran the test sends its lines, the parent sends none. A
    # copy that exits removes its own socket, not the parent's.
    (tmp_path / "app.py").write_text(
        "def pick(n):\n"
        "    if n == 1:\n"
        "        return 'one'\n"
        "    return 'other'\n")
    got, log = run_case({"mode": "fork"}, tmp_path)
    assert got["sockets"] == sorted(["coverage_control.sock", f"coverage_control-{got['child']}.sock"]), log
    assert got["answers"] == ["ACK proto=2\n"] * 4, log
    assert sorted(got["lines"]) == [[], [2, 3]], log
    assert got["after_exit"] == ["coverage_control.sock"], log


NEW_PYTHON = sys.version_info >= (3, 12)  # has sys.monitoring


@pytest.mark.parametrize("take_slot", [
    False,
    pytest.param(True, marks=pytest.mark.skipif(not NEW_PYTHON, reason="no sys.monitoring")),
])
def test_each_letter_has_the_lines_its_test_ran(take_slot, tmp_path):
    # Python 3.12+ counts each line once and then stops counting it; the next
    # START counts it again. The second test runs lines the first one ran.
    # A slot another tool holds makes the agent use the trace module, with the
    # same letters.
    # Code with no file (exec's <string>) is not app code, though the name,
    # read as a path, is in the app's directory.
    (tmp_path / "app.py").write_text(
        "def pick(n):\n"
        "    if n == 1:\n"
        "        return 'one'\n"
        "    exec('x = 1')\n"
        "    return 'other'\n")
    got, log = run_case({"mode": "letter", "take_slot": take_slot,
                         "tests": [["t1", [1, 1, 1]], ["t2", [1, 2]]]}, tmp_path)
    assert got["monitoring"] is (NEW_PYTHON and not take_slot), log
    assert got["end"] == [True, True], log
    lines = [{pathlib.Path(f).name: sorted(v) for f, v in letter["executedLinesByFile"].items()}
             for letter in got["letters"]]
    assert [letter["id"] for letter in got["letters"]] == ["t1", "t2"], log
    assert lines == [{"app.py": [2, 3]}, {"app.py": [2, 3, 4, 5]}], log
    # No keploy-build.json: the lines still go, for dedup, with why the code
    # view has nothing.
    assert [letter["reason"]["code"] for letter in got["letters"]] == ["no_build_file"] * 2, log
    assert [letter["language"] for letter in got["letters"]] == ["python"] * 2, log
    assert not any("executedBlocksByFile" in letter for letter in got["letters"]), log


PICK_APP = ("def pick(n):\n"
            "    if n == 1:\n"
            "        return 'one'\n"
            "    return 'other'\n")


def build_map(root):
    p = subprocess.run([sys.executable, "-m", "keploy_agent", "build", str(root)],
                       env=agent_env(None), capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    return json.loads((root / "keploy-build.json").read_text())


def test_with_the_map_a_letter_has_its_blocks_and_the_first_of_a_set_the_map(tmp_path):
    (tmp_path / "app.py").write_text(PICK_APP)
    m = build_map(tmp_path)
    got, log = run_case({"mode": "letter", "tests": [["s1/t1", [1]], ["s1/t2", [2]], ["s2/t1", [1]]]}, tmp_path)
    one, two, three = got["letters"]
    assert one["executedBlocksByFile"] == {"app.py": [[2, 0, 2, 0, 1], [3, 0, 3, 0, 1]]}, log
    assert two["executedBlocksByFile"] == {"app.py": [[2, 0, 2, 0, 1], [4, 0, 4, 0, 1]]}, log
    assert one["metaHash"] == two["metaHash"] == m["buildId"], log
    assert one["totals"] == {"statements": len(m["blocks"]["app.py"]), "coveredStatements": 2}, log
    # The map goes once per test set.
    assert (one["buildBlocks"], one["buildFuncs"]) == (m["blocks"], m["funcs"]), log
    assert "buildBlocks" not in two and "buildBlocks" in three, log
    assert not any("reason" in letter for letter in got["letters"]), log
    # The lines dedup reads are the same as with no map.
    assert [sorted(v) for v in one["executedLinesByFile"].values()] == [[2, 3]], log


def test_code_changed_after_the_map_was_made_is_said(tmp_path):
    (tmp_path / "app.py").write_text(PICK_APP)
    build_map(tmp_path)
    (tmp_path / "app.py").write_text(PICK_APP + "# changed after the build\n")
    got, log = run_case({"mode": "letter", "tests": [["t1", [1]]]}, tmp_path)
    letter = got["letters"][0]
    assert letter["reason"]["code"] == "build_file_stale", log
    assert "executedBlocksByFile" not in letter, log
    assert [sorted(v) for v in letter["executedLinesByFile"].values()] == [[2, 3]], log


def test_the_agent_does_not_keep_a_program_alive(tmp_path):
    # A helper script run under Keploy (one that imports the app, say) ends
    # when its own work ends.
    sock_dir = tempfile.mkdtemp(prefix="kc")
    try:
        p = subprocess.run([sys.executable, "-c", "import keploy_agent; print('done')"],
                           cwd=tmp_path, env=agent_env(sock_dir),
                           capture_output=True, text=True, timeout=30)
    finally:
        shutil.rmtree(sock_dir, ignore_errors=True)
    assert p.returncode == 0, p.stderr
    assert p.stdout == "done\n", p.stderr


def test_the_apps_log_setup_is_left_alone(tmp_path):
    # The app's own log lines keep the app's format; the agent's carry its own.
    code = ("import logging, keploy_agent\n"
            "logging.basicConfig(format='APP %(message)s', level=logging.INFO)\n"
            "logging.info('hello')\n")
    sock_dir = tempfile.mkdtemp(prefix="kc")
    try:
        p = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=agent_env(sock_dir),
                           capture_output=True, text=True, timeout=30)
    finally:
        shutil.rmtree(sock_dir, ignore_errors=True)
    assert p.returncode == 0, p.stderr
    assert "APP hello" in p.stderr.splitlines(), p.stderr
    assert "[Keploy Agent]" in p.stderr, p.stderr


BUILD_APP = '''import functools


def deco(f):
    @functools.wraps(f)
    def wrap(*a):
        return f(*a)
    return wrap


@deco
def get_user(uid):
    if uid == 0:
        return None
    return {"id": uid}


class Repo:
    def find(self, uid):
        def check(n):
            return n > 0
        return check(uid)
'''


def test_build_writes_every_line_and_function_of_the_app(tmp_path):
    (tmp_path / "app.py").write_text(BUILD_APP)
    (tmp_path / "bad.py").write_text("def broken(:\n")
    for folder in ["venv", ".git", "__pycache__"]:  # not the app's code
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "x.py").write_text("x = 1\n")
    (tmp_path / "venv" / "pyvenv.cfg").write_text("")
    p = subprocess.run([sys.executable, "-m", "keploy_agent", "build", str(tmp_path)],
                       env=agent_env(None), capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    assert "skipped" in p.stderr and "bad.py" in p.stderr, p.stderr
    m = json.loads((tmp_path / "keploy-build.json").read_text())
    assert sorted(m["files"]) == ["app.py"]
    funcs = m["funcs"]["app.py"]
    # A function starts at its first body line (with that line's decorators):
    # its own def and decorator lines run when the module loads.
    assert [(f["name"], f["span"][0], f["span"][2]) for f in funcs] == [
        ("deco", 5, 8), ("deco.wrap", 7, 7), ("get_user", 13, 15),
        ("Repo.find", 20, 22), ("Repo.find.check", 21, 21)]
    lines = {b[0] for b in m["blocks"]["app.py"]}
    in_a_function = lambda n: any(f["span"][0] <= n <= f["span"][2] for f in funcs)

    # Every line a call runs is in the map, inside a function.
    code = (f"import sys; sys.path.insert(0, {str(tmp_path)!r}); import app; ran = set()\n"
            "def t(f, e, a):\n"
            "    if e == 'line' and f.f_code.co_filename == app.__file__: ran.add(f.f_lineno)\n"
            "    return t\n"
            "sys.settrace(t); app.get_user(0); app.get_user(7); app.Repo().find(3)\n"
            "sys.settrace(None); print(sorted(ran))\n")
    ran = json.loads(subprocess.run([sys.executable, "-c", code], env=agent_env(None), capture_output=True,
                                    text=True, timeout=60).stdout)
    assert set(ran) == {7, 13, 14, 15, 20, 21, 22}
    assert set(ran) <= lines and all(map(in_a_function, ran))
    # The lines that only run when the module loads are in the map, outside every function.
    startup = {1, 4, 11, 12, 18, 19}
    assert startup <= lines and not any(map(in_a_function, startup))
