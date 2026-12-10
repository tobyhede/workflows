"""Runs one step of the reusable workflow on its own, with a controlled environment, for the unit tests.

Every Python step runs from a file in steps/, which the workflow checks out from this repository. Such a step names its
file in its env, as STEP_FILE, and run_step runs that same file from this repository, beside the shared helper module
it imports, so the tests run exactly what ships, the way the runner would: with python3, and with GITHUB_OUTPUT,
GITHUB_STEP_SUMMARY and RUNNER_TEMP pointing at temporary files. Nothing else is inherited from the environment running
the tests, so no proxy settings or real tokens leak in.

No Python code is read out of the workflow. yq reads only the workflow's structure (jobs, step ids, env, settings) and
the short bash run scripts that start each step file, which run_step_as_written runs with bash.

Needs python3 (3.10 or later) and yq. Either yq works: mikefarah's (as on GitHub's ubuntu-latest runners) or
the Python jq wrapper.

StubServer is a GitHub API stand-in on 127.0.0.1, answering each path with the status and body a test gives it.
"""

import contextlib
import email.message
import functools
import http.server
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "claude-review.yml"
# This repository's own test of the reusable workflow, whose verify job runs a step file too. Each function below that
# reads a workflow takes it as workflow, which is the reusable workflow unless a test names this one.
SELF_TEST = ROOT / ".github" / "workflows" / "self-test.yml"
# The example caller each repository copies, and this repository's own copy of it (see the README).
EXAMPLE = ROOT / "examples" / "claude-review.yml"
OWN_CALLER = ROOT / ".github" / "workflows" / "code-review.yml"
# Where the step files live in this repository.
STEPS_DIR = ROOT / "steps"
# The README, whose examples some tests check.
README = ROOT / "README.md"
# Where the workflow checks out this repository, in the job's workspace. Each job that checks it out names that
# directory in its env as WORKFLOW_FILES, and a step names a file in it from there.
CHECKOUT_PATH = ".cipherstash-workflows"
WORKFLOW_FILES = f"${{{{ github.workspace }}}}/{CHECKOUT_PATH}"
WORKFLOW_FILES_PREFIX = "${{ env.WORKFLOW_FILES }}/"


@functools.cache
def _yq(query, workflow=WORKFLOW):
    """yq's raw output for query over the workflow, which the tests only read, so each query runs once."""
    result = subprocess.run(["yq", "-r", query, str(workflow)], capture_output=True, text=True, check=True)
    return result.stdout


def readme_after(heading):
    """The README's text after the line heading (such as "#### Choosing the trigger events"), or None when the
    README has no such line."""
    _, found, after = README.read_text(encoding="utf-8").partition(f"{heading}\n")
    return after if found else None


def yaml_block_query(text, query):
    """yq's raw output, stripped, for query over the first yaml code block in text, or None when text has none."""
    match = re.search(r"```yaml\n(.*?)```", text, re.DOTALL)
    if match is None:
        return None
    result = subprocess.run(["yq", "-r", query, "-"], input=match.group(1), capture_output=True, text=True, check=True)
    return result.stdout.strip()


def _step_query(job, step_id):
    return f'.jobs.{job}.steps[] | select(.id == "{step_id}")'


def step_field(job, step_id, path, workflow=WORKFLOW):
    """yq's raw output for path (such as .with.path or ."continue-on-error") in the step, without its line break."""
    return _yq(f"{_step_query(job, step_id)} | {path}", workflow).strip()


class StepResult:
    """What a step run left behind: its exit code, its standard output and error, its outputs and its summary."""

    def __init__(self, returncode, stdout, stderr, output_file, summary):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.output_file = output_file
        self.summary = summary
        self.outputs = parse_outputs(output_file)

    def errors(self):
        """The messages of the ::error:: annotations the step printed."""
        return [line[len("::error::"):] for line in self.stdout.splitlines() if line.startswith("::error::")]

    def warnings(self):
        """The messages of the ::warning:: annotations the step printed."""
        return [line[len("::warning::"):] for line in self.stdout.splitlines() if line.startswith("::warning::")]

    def everything(self):
        """All the text the step produced, for checking that a secret appears nowhere."""
        return "\n".join([self.stdout, self.stderr, self.output_file, self.summary])


def parse_outputs(text):
    """Reads a GITHUB_OUTPUT file as the runner does. A name written twice keeps its last value."""
    outputs = {}
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if line == "":
            continue
        if "<<" in line and ("=" not in line or line.index("<<") < line.index("=")):
            name, delimiter = line.split("<<", 1)
            value = []
            while i < len(lines) and lines[i] != delimiter:
                value.append(lines[i])
                i += 1
            if i == len(lines):
                raise ValueError(f"output {name!r} has no closing delimiter")
            i += 1
            outputs[name] = "\n".join(value)
        else:
            name, value = line.split("=", 1)
            outputs[name] = value
    return outputs


@functools.cache
def step_script(job, step_id, workflow=WORKFLOW):
    """The step's run script and shell, read out of the workflow. Only bash scripts are run from it."""
    script = _yq(_step_query(job, step_id) + " | .run", workflow)
    if script.strip() in ("", "null"):
        raise LookupError(f"no step with id {step_id!r} and a run script in job {job!r} of {workflow}")
    shell = _yq(_step_query(job, step_id) + ' | .shell // ""', workflow).strip()
    return script, shell


@functools.cache
def file_steps(workflow=WORKFLOW):
    """(job, step id) for every step of the workflow that runs a step file, named by its env's STEP_FILE."""
    steps = []
    # A job that calls a reusable workflow has no steps.
    for job in _yq(".jobs | keys | .[]", workflow).split():
        for step_id in _yq(f'.jobs.{job}.steps[]? | select(.env.STEP_FILE != null) | .id', workflow).split("\n"):
            if step_id:
                steps.append((job, step_id))
    return tuple(steps)


def file_steps_without_id(workflow=WORKFLOW):
    """The names of the steps that run a step file but have no id, which file_steps cannot list and the tests cannot
    find."""
    names: list[str] = []
    for job in _yq(".jobs | keys | .[]", workflow).split():
        query = f'.jobs.{job}.steps[]? | select(.env.STEP_FILE != null and .id == null) | (.name // "(unnamed)")'
        names.extend(line for line in _yq(query, workflow).split("\n") if line)
    return names


def step_shells(workflow=WORKFLOW):
    """The shell every step of the workflow names, or "" for the default."""
    return _yq('.jobs[].steps[]? | (.shell // "")', workflow).splitlines()


def checked_out_file(job, step_id, name, workflow=WORKFLOW):
    """The file, in this repository, that the step's env value name gives as a path in the job's WORKFLOW_FILES."""
    value = _yq(_step_query(job, step_id) + f' | .env.{name} // ""', workflow).strip()
    job_files = _yq(f'.jobs.{job}.env.WORKFLOW_FILES // ""', workflow).strip()
    if job_files != WORKFLOW_FILES or not value.startswith(WORKFLOW_FILES_PREFIX):
        raise LookupError(
            f"step {step_id!r} in job {job!r} has no {name} in {CHECKOUT_PATH}: {value!r}, "
            f"with WORKFLOW_FILES {job_files!r}"
        )
    return ROOT / value[len(WORKFLOW_FILES_PREFIX):]


@functools.cache
def step_file_path(job, step_id, workflow=WORKFLOW):
    """The step file, in this repository, that the step's STEP_FILE names in the workflow's checkout."""
    return checked_out_file(job, step_id, "STEP_FILE", workflow)


@contextlib.contextmanager
def step_file_copy(job, step_id, helpers_source=None):
    """Copies the step's file into a temporary directory of its own and yields the copy's path, for a step whose
    checkout is partial or broken: helpers_source, if given, is written beside it as helpers.py, which is otherwise
    missing."""
    with tempfile.TemporaryDirectory() as temp:
        step_file = step_file_path(job, step_id)
        copy = pathlib.Path(temp) / step_file.name
        shutil.copy(step_file, copy)
        if helpers_source is not None:
            (copy.parent / "helpers.py").write_text(helpers_source, encoding="utf-8")
        yield copy


@functools.cache
def step_env_names(job, step_id, workflow=WORKFLOW):
    """The names in the step's env block."""
    return frozenset(_yq(_step_query(job, step_id) + " | (.env // {}) | keys | .[]", workflow).split())


def run_step(
    job, step_id, env, api_url="http://127.0.0.1:9", substitutions=None, timeout=20, runner=None, workflow=WORKFLOW
):
    """Runs the step with only the given env (plus the runner's own variables) and returns a StepResult.

    The step must name a step file; it runs that file, from a copy of steps/ so that the shared helper module is beside
    it.

    substitutions maps text in the step's code to its replacement, such as a timeout constant lowered for a test. For
    a step file, the code is the file and the modules beside it, such as the shared helper module. Each piece of text
    must appear exactly once in all of that code, so a test fails loudly if the code changes under it.
    """
    undeclared = set(env) - step_env_names(job, step_id, workflow)
    if undeclared:
        raise AssertionError(f"step {step_id!r} does not declare env {sorted(undeclared)}")
    # The step file and every module beside it, which the step may import. step_file_path raises for a step that
    # names no step file.
    step_file = step_file_path(job, step_id, workflow)
    sources = {path.name: path.read_text(encoding="utf-8") for path in step_file.parent.glob("*.py")}
    main = step_file.name
    for name, source in sources.items():
        # Untrusted text must reach a script through env, never through an expression placed in the script.
        if "${{" in source:
            raise AssertionError(f"step {step_id!r} has a workflow expression inside {name}")
    for old, new in (substitutions or {}).items():
        count = sum(source.count(old) for source in sources.values())
        if count != 1:
            raise AssertionError(f"expected {old!r} once in step {step_id!r}, found it {count} times")
        sources = {name: source.replace(old, new) for name, source in sources.items()}

    def command(temp):
        # A directory of its own, so python3 finds the step's modules beside it and nothing else.
        code = temp / "code"
        code.mkdir()
        for name, source in sources.items():
            (code / name).write_text(source, encoding="utf-8")
        return [sys.executable, str(code / main)]

    return _run(command, env, api_url, timeout, runner)


def run_step_as_written(job, step_id, env, api_url="http://127.0.0.1:9", timeout=20, runner=None, workflow=WORKFLOW):
    """Runs the step's run script exactly as the workflow writes it, with bash, and returns a StepResult.

    For a step whose script only starts its step file, this checks what the script does around the file, such as when
    the file was not checked out; the env gives the file's path as STEP_FILE. The file itself is tested with run_step.
    """
    undeclared = set(env) - step_env_names(job, step_id, workflow)
    if undeclared:
        raise AssertionError(f"step {step_id!r} does not declare env {sorted(undeclared)}")
    script, shell = step_script(job, step_id, workflow)
    if shell not in ("", "bash"):
        raise AssertionError(f"step {step_id!r} uses shell {shell!r}, not bash")
    if "${{" in script:
        raise AssertionError(f"step {step_id!r} has a workflow expression inside its script")

    def command(temp):
        path = temp / "step.sh"
        path.write_text(script, encoding="utf-8")
        # The runner's default shell for a run script.
        return ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(path)]

    return _run(command, env, api_url, timeout, runner)


def compact(value):
    """value as compact JSON, as jq -c and the steps write a decision."""
    return json.dumps(value, separators=(",", ":"))


def run_decide(event, event_name, runner=None, **env):
    """Runs the decide job's first step, as the workflow writes it, on event, and returns a StepResult. The env is the
    workflow inputs' defaults, which a real run always passes, with any given env in place of them."""
    with tempfile.TemporaryDirectory() as temp:
        event_path = pathlib.Path(temp) / "event.json"
        event_path.write_text(json.dumps(event), encoding="utf-8")
        return run_step_as_written(
            "decide",
            "first",
            {
                "REVIEW_AGENT": "cipherstash-agent",
                "AUTHORIZATION": "team",
                "REVIEW_DRAFTS": "false",
                "CHECKOUT_OUTCOME": "success",
                "REQUEST_DECISION_FILE": str(ROOT / "request-decision" / "decision.jq"),
                **env,
            },
            runner={"GITHUB_EVENT_NAME": event_name, "GITHUB_EVENT_PATH": str(event_path), **(runner or {})},
        )


# The runner's own variables that every step sees, as GitHub sets them for a run in cipherstash/example. A test changes
# or adds one with run_step's or run_step_as_written's runner argument.
RUNNER_VARIABLES = {
    "GITHUB_REPOSITORY": "cipherstash/example",
    "GITHUB_SERVER_URL": "https://github.com",
    "GITHUB_RUN_ID": "1234567890",
    "GITHUB_RUN_ATTEMPT": "1",
}
RUN_URL = "https://github.com/cipherstash/example/actions/runs/1234567890/attempts/1"


def _run(command, env, api_url, timeout, runner=None):
    """Runs command(temp directory) with only env plus the runner's own variables, and returns a StepResult. runner
    changes or adds runner variables, such as GITHUB_EVENT_PATH; one set to None is left out."""
    with tempfile.TemporaryDirectory() as temp_name:
        temp = pathlib.Path(temp_name)
        output_path = temp / "output"
        summary_path = temp / "summary"
        output_path.touch()
        summary_path.touch()
        runner_temp = temp / "runner"
        runner_temp.mkdir()
        full_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LC_ALL": "C.UTF-8",
            "GITHUB_OUTPUT": str(output_path),
            "GITHUB_STEP_SUMMARY": str(summary_path),
            "GITHUB_API_URL": api_url,
            **RUNNER_VARIABLES,
            "RUNNER_TEMP": str(runner_temp),
            **(runner or {}),
            **env,
        }
        full_env = {name: value for name, value in full_env.items() if value is not None}
        # A step that fails is a result to check, not an error here.
        completed = subprocess.run(
            command(temp), env=full_env, capture_output=True, text=True, timeout=timeout, check=False
        )
        return StepResult(
            completed.returncode,
            completed.stdout,
            completed.stderr,
            output_path.read_text(encoding="utf-8"),
            summary_path.read_text(encoding="utf-8"),
        )


def closed_port_url():
    """A URL on 127.0.0.1 that nothing listens on, for a connection that is refused."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}"


class StubServer:
    """A stand-in for the GitHub API on 127.0.0.1.

    routes maps a path, for GET and POST alike, to one of:

    - (status, body), or (status, body, headers) to add headers to the answer. A 3xx answer without a Location header
      gets one pointing at a port nothing listens on.
    - slow(seconds, route), for one of these answers after that many seconds.
    - HANG, for an answer that never comes.
    - DROP, for a connection closed without an answer.
    - drip(status), for an answer whose status and headers arrive at once and whose body then sends one byte every
      50 ms and never ends, so no single read times out but the answer never completes. DRIP is drip(200).

    A path with no route answers 404. Every request is recorded in requests as (method, path, headers), and its body,
    as bytes (empty for a GET), at the same place in bodies. Headers are looked up by name ignoring case, as HTTP does.
    Use as a context manager.
    """

    class Drip:
        """An answer with this status whose body never ends."""

        def __init__(self, status):
            self.status = status

    class Slow:
        """An answer that arrives only after this many seconds."""

        def __init__(self, seconds, route):
            self.seconds = seconds
            self.route = route

    HANG = object()
    DROP = object()
    DRIP = Drip(200)

    @staticmethod
    def slow(seconds, route):
        return StubServer.Slow(seconds, route)

    @staticmethod
    def drip(status):
        return StubServer.Drip(status)

    def __init__(self, routes=None):
        self.routes = dict(routes or {})
        self.requests: list[tuple[str, str, email.message.Message]] = []
        self.bodies: list[bytes] = []
        self._release = threading.Event()
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.answer("GET")

            def do_POST(self):
                self.answer("POST")

            def answer(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                # Headers stay a message, so a lookup by name ignores case as HTTP does.
                stub.requests.append((method, self.path, self.headers))
                stub.bodies.append(body)
                route = stub.routes.get(self.path, (404, '{"message": "Not Found"}'))
                if isinstance(route, StubServer.Slow):
                    time.sleep(route.seconds)
                    route = route.route
                if route is StubServer.HANG:
                    stub._release.wait(10)
                    return
                if route is StubServer.DROP:
                    # Closes the connection without an answer.
                    self.close_connection = True
                    return
                if isinstance(route, StubServer.Drip):
                    self.send_response(route.status)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    try:
                        while not stub._release.wait(0.05):
                            self.wfile.write(b" ")
                            self.wfile.flush()
                    except OSError:
                        pass
                    self.close_connection = True
                    return
                status, body, *rest = route
                headers = dict(rest[0]) if rest else {}
                if 300 <= status < 400:
                    headers.setdefault("Location", "http://127.0.0.1:9/elsewhere")
                data = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.005}, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._release.set()
        self._server.shutdown()
        self._server.server_close()
        return False

    def paths(self):
        return [path for _, path, _ in self.requests]


class Expression:
    """Evaluates a job's `if:` condition, or another expression, as GitHub does, for the little of GitHub's expression
    language the workflows use: context paths such as `github.` and `needs.`, with `*` object filters, string literals,
    true, false, ==, !=, !, && and || with parentheses, the functions startsWith, contains, fromJSON and format, and the
    status function cancelled(), which is true when the context's "cancelled" is. As in GitHub, a missing property is
    null, && and || give one of their operands, == compares strings ignoring case, as startsWith and contains do, and
    fromJSON of text that is not JSON is an
    error. Both sides of && and || are always evaluated, so an expression that needs GitHub to stop early to avoid an
    error fails here."""

    TOKEN = re.compile(
        r"\s*(?:(&&|\|\||==|!=|!|\(|\)|,)|'((?:[^']|'')*)'|([A-Za-z_][A-Za-z0-9_.*-]*)(?=\s*(\())?"
        r"|\.([A-Za-z_][A-Za-z0-9_.-]*))"
    )

    def __init__(self, text, context):
        self.cancelled = bool(context.get("cancelled"))
        text = text.strip()
        if text.startswith("${{") and text.endswith("}}"):
            text = text[3:-2]
        self.tokens = []
        position = 0
        while text[position:].strip():
            match = self.TOKEN.match(text, position)
            if match is None:
                raise ValueError(f"cannot read the expression at {text[position:]!r}")
            operator, literal, name, call, member = match.groups()
            if member:
                # A property of what comes before it, such as fromJSON(...).decision.
                self.tokens.append(("member", member))
            elif operator:
                self.tokens.append(("op", operator))
            elif literal is not None:
                self.tokens.append(("value", literal.replace("''", "'")))
            elif call:
                self.tokens.append(("function", name))
            else:
                self.tokens.append(("value", self.lookup(name, context)))
            position = match.end()
        self.position = 0

    @staticmethod
    def lookup(name, context):
        if name in ("true", "false", "null"):
            return {"true": True, "false": False, "null": None}[name]
        # A `*` filter gives a list of the property that follows from each item, as GitHub's object filters do.
        found, filtered = context, False
        for part in name.split("."):
            if part == "*":
                items = found if isinstance(found, list) else list(found.values()) if isinstance(found, dict) else []
                found, filtered = items, True
            elif filtered:
                found = [item.get(part) for item in found if isinstance(item, dict)]
            else:
                found = found.get(part) if isinstance(found, dict) else None
        return found

    def peek(self):
        return self.tokens[self.position] if self.position < len(self.tokens) else (None, None)

    def take(self, operator):
        if self.peek() == ("op", operator):
            self.position += 1
            return True
        return False

    def evaluate(self):
        return bool(self.result())

    def result(self):
        result = self.either()
        if self.position != len(self.tokens):
            raise ValueError("the expression has text left over")
        return result

    def render(self):
        """The value as GitHub writes it into an `env:` entry: true and false in lower case, null as empty."""
        return self.text(self.result())

    def either(self):
        left = self.both()
        while self.take("||"):
            right = self.both()
            left = left or right
        return left

    def both(self):
        left = self.comparison()
        while self.take("&&"):
            right = self.comparison()
            left = left and right
        return left

    def comparison(self):
        left = self.unary()
        for operator in ("==", "!="):
            if self.take(operator):
                right = self.unary()
                same = self.same(left, right)
                return same if operator == "==" else not same
        return left

    @staticmethod
    def same(left, right):
        if isinstance(left, str) and isinstance(right, str):
            return left.lower() == right.lower()
        return type(left) is type(right) and left == right

    @staticmethod
    def text(value):
        """A value as GitHub casts it to a string: null is empty, true and false are lower case."""
        if value is None:
            return ""
        if isinstance(value, bool):
            return "true" if value else "false"
        return str(value)

    @classmethod
    def call(cls, name, arguments):
        if name == "startsWith":
            whole, start = arguments
            return cls.text(whole).lower().startswith(cls.text(start).lower())
        if name == "contains":
            search, item = arguments
            if isinstance(search, list):
                return any(cls.same(element, item) for element in search)
            return cls.text(item).lower() in cls.text(search).lower()
        if name == "fromJSON":
            return json.loads(arguments[0])
        if name == "format":
            template, *values = arguments
            for number, item in enumerate(values):
                template = template.replace(f"{{{number}}}", cls.text(item))
            return template
        raise ValueError(f"the function {name!r} is not known")

    def unary(self):
        if self.take("!"):
            return not self.unary()
        result = self.primary()
        while self.peek()[0] == "member":
            result = self.lookup(self.peek()[1], result)
            self.position += 1
        return result

    def primary(self):
        if self.take("("):
            result = self.either()
            if not self.take(")"):
                raise ValueError("a parenthesis is not closed")
            return result
        kind, token = self.peek()
        if kind == "function":
            self.position += 1
            if not self.take("("):
                raise ValueError(f"the function {token!r} has no arguments")
            if token == "cancelled":
                if not self.take(")"):
                    raise ValueError("cancelled() takes no arguments")
                return self.cancelled
            arguments = [self.either()]
            while self.take(","):
                arguments.append(self.either())
            if not self.take(")"):
                raise ValueError(f"the call to {token!r} is not closed")
            return self.call(token, arguments)
        if kind != "value":
            raise ValueError(f"expected a value, found {token!r}")
        self.position += 1
        return token
