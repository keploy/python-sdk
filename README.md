# Keploy Python Coverage Agent

The Keploy Python Coverage Agent (`keploy-agent`) lets Keploy (enterprise version) see which lines of your Python app each test runs. Keploy uses that to find duplicate tests (dedup) and, in Kubernetes, to show the Code Coverage view: every file and function of your app, with the lines your tests ran and the ones they did not.

It uses only Python's standard library, and needs Python 3.9 or newer.

## Installation and Usage

### Step 1: Install the Agent

Install the `keploy-agent` package from PyPI into your app's environment:

```bash
pip install keploy-agent
```

If you are developing the agent, install it in editable mode from a checkout of this repository instead:

```bash
pip install -e /path/to/python-sdk
```

### Step 2: Import it in Your Application

Import `keploy_agent` at the **very top** of your application's main file (e.g., `app.py`, `main.py`), before your own code is imported:

```python
import keploy_agent  # <-- Add this line at the top
from flask import Flask

app = Flask(__name__)

@app.get("/")
def hello():
    return "Hello, World!"

if __name__ == "__main__":
    app.run()
```

The agent works only when Keploy runs the app: Keploy sets `KEPLOY_COVERAGE_DIR`, the folder the agent's sockets go in. Anywhere else, such as in production, the import does nothing, so the app runs at full speed.

### Step 3: Make the Code Map at Build Time

For the Code Coverage view, add one line to your Dockerfile, after your app's code is copied:

```dockerfile
COPY . /app
WORKDIR /app
RUN python -m keploy_agent build
```

`python -m keploy_agent build [root]` reads your app's `.py` files (not installed packages, virtual environments or hidden folders) and writes `keploy-build.json` at the app's root: every line that can run and every function, so files and lines no test ran show too. Run it again whenever the code changes; the image build does that for you. Dedup works without it.

### Step 4: Run with Keploy

On your machine or in CI, replay your tests with dedup:

```bash
sudo -E keploy-enterprise test -c "python3 app.py" --language python --dedup
```

Now you will see `dedupData.yaml` getting created.

Run `sudo -E keploy-enterprise dedup` to get the tests which are duplicate in `duplicates.yaml` file

In order to remove the duplicate tests, run the following command:

```bash
sudo -E keploy-enterprise dedup --rm
```

In Kubernetes, Keploy's auto-replay finds a Python app by its program (`python`, `python3`, `python3.12`, ...) and gives the agent its socket folder by itself: Steps 1 to 3 are all you add.

## Several Copies of the App

gunicorn and uvicorn can run several copies (workers) of your app, each with its own counts:

```bash
gunicorn -w 4 app:app
uvicorn --workers 4 main:app
gunicorn -w 4 --preload app:app
```

Each copy opens its own socket (`coverage_control.sock` for the first, `coverage_control-<pid>.sock` for the others), and Keploy asks every copy and joins their lines. With `--preload`, the workers gunicorn forks from the loaded app each start afresh with their own socket.

## How Fast It Is

- **Not under Keploy** (production): the agent does nothing.
- **Python 3.12 and newer:** the agent uses `sys.monitoring`. Each line tells the agent once per test that it ran, then costs nothing more, so a test runs about as fast as without the agent. Counting starts at the first test, not when the app starts.
- **Python 3.9 to 3.11**, or when another tool (a debugger, coverage.py) already uses `sys.monitoring`: the agent uses Python's `trace` module, which runs on every line, so the app is slower while Keploy runs it.

## Settings

| Variable | Set by | What it does |
|---|---|---|
| `KEPLOY_COVERAGE_DIR` | Keploy | The folder of the agent's sockets. Not set: the agent does nothing. |
| `KEPLOY_COVERAGE_BUILD` | You, optional | The path of `keploy-build.json`, when it is not at the app's root. |
| `KEPLOY_APP_SOURCE_DIR` | You, optional | The app's root folder, when it is not the folder the app runs in. Only files under it are counted. |

## When a Test Has No Code View

The agent still sends a test's lines (so dedup works), and says why the Code Coverage view has nothing for it:

| Reason | Meaning | Fix |
|---|---|---|
| `no_build_file` | No `keploy-build.json` was found. | Add `RUN python -m keploy_agent build` to the Dockerfile, or set `KEPLOY_COVERAGE_BUILD`. |
| `build_file_stale` | The code is not the code `keploy-build.json` was made from. | Run `python -m keploy_agent build` after the code is copied. |
