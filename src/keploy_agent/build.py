"""`python -m keploy_agent build [root]`: writes keploy-build.json at the app's
root, once, at build time (a Dockerfile step, after the app's code is copied).

It is the app's code as coverage sees it: every line that can run and every
function, for every app file, not only the files a test loads. The agent
sends it with the coverage, so lines and files no test ran show too.

A line is a block [line, 0, line, 0, 1]: Python reports lines, not columns.
A function starts at its first body line: its `def` and decorator lines run
when the module loads, so they are the code around it, not the function.
"""

from __future__ import annotations
import ast, dis, hashlib, json, os, pathlib, sys

BUILD_FILE = "keploy-build.json"
VERSION    = 1
AGENT_DIR  = pathlib.Path(__file__).parent.resolve()
SKIP_DIRS  = {"__pycache__", "site-packages", "dist-packages", "node_modules"}


def app_files(root: pathlib.Path):
    """The app's .py files under root, sorted: not hidden folders, installed
    packages, virtual environments or this agent."""
    for d, dirs, names in os.walk(root):
        dirs[:] = sorted(x for x in dirs if not x.startswith(".") and x not in SKIP_DIRS
                         and not (pathlib.Path(d, x) / "pyvenv.cfg").exists()
                         and pathlib.Path(d, x).resolve() != AGENT_DIR)
        for n in sorted(names):
            if n.endswith(".py"):
                yield pathlib.Path(d, n)


def lines_of(code) -> set[int]:
    """Every line the compiled code can run, nested code included."""
    lines = {line for _, line in dis.findlinestarts(code) if line}
    for c in code.co_consts:
        if hasattr(c, "co_code"):
            lines |= lines_of(c)
    return lines


def funcs_of(tree: ast.AST) -> list[dict]:
    """Every function, named as written (Class.method, outer.inner), with its
    span [firstBodyLine, 0, endLine, endCol]; sorted by start, outer first."""
    funcs = []

    def walk(node, prefix):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = prefix + child.name
                # The first body statement starts at its own decorators, if any.
                first = child.body[0]
                start = min([first.lineno] + [d.lineno for d in getattr(first, "decorator_list", [])])
                funcs.append({"name": name, "span": [start, 0, child.end_lineno, child.end_col_offset + 1]})
                walk(child, name + ".")
            elif isinstance(child, ast.ClassDef):
                walk(child, prefix + child.name + ".")
            else:
                walk(child, prefix)

    walk(tree, "")
    funcs.sort(key=lambda f: (f["span"][0], -f["span"][2]))
    return funcs


def build(root: pathlib.Path) -> dict:
    blocks, funcs, files = {}, {}, {}
    for path in app_files(root):
        src = path.read_bytes()
        try:
            tree = ast.parse(src, str(path))
            code = compile(tree, str(path), "exec")
        except (SyntaxError, ValueError) as e:
            print(f"keploy-agent: skipped {path}: {e}", file=sys.stderr)
            continue
        rel = path.relative_to(root).as_posix()
        blocks[rel] = [[line, 0, line, 0, 1] for line in sorted(lines_of(code))]
        funcs[rel] = funcs_of(tree)
        files[rel] = hashlib.sha256(src).hexdigest()
    # The same code gives the same id, wherever it is built.
    build_id = hashlib.sha256(json.dumps([blocks, funcs, files], sort_keys=True).encode()).hexdigest()
    return {"version": VERSION, "buildId": build_id, "blocks": blocks, "funcs": funcs, "files": files}


def main(args: list[str]) -> int:
    if not args or args[0] != "build" or len(args) > 2:
        print("usage: python -m keploy_agent build [root]", file=sys.stderr)
        return 2
    root = pathlib.Path(args[1] if len(args) == 2 else ".").resolve()
    manifest = build(root)
    out = root / BUILD_FILE
    out.write_text(json.dumps(manifest, separators=(",", ":")))
    print(f"keploy-agent: {len(manifest['files'])} files, "
          f"{sum(map(len, manifest['blocks'].values()))} lines, "
          f"{sum(map(len, manifest['funcs'].values()))} functions; "
          f"build {manifest['buildId'][:12]}; wrote {out}")
    return 0
