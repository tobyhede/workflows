"""Helpers shared by the reusable workflow's Python steps.

Each step file in this directory imports what it needs from here, so a hardening fix is made once and reaches every
step. Python's standard library only (3.10 features), so nothing is installed when a step runs.

A step reads its inputs only from environment variables that the workflow sets, never from a workflow expression placed
in the code.
"""

import contextlib
import http.client
import json
import os
import re
import signal
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterator
from types import FrameType
from typing import Any, NoReturn

# Seconds to wait to connect, and then for each read of the answer.
TIMEOUT_SECONDS = 10
# Seconds one request may take in all, however slowly the answer arrives.
TOTAL_SECONDS = 30

# Every GitHub listing the steps read (reviews, events, comments, reactions) is read this many items to a page.
PAGE_SIZE = 100

# What the settle job's unchanged-push check and the self-test's check of it both read, so the two cannot drift apart.
# The most of a comparison's body that is read. A larger answer is not a complete one.
MAX_COMPARISON_BYTES = 32 * 1024 * 1024
# The most pages of a pull request's reviews that are read.
MAX_REVIEW_PAGES = 5
# GitHub lists at most this many files in a comparison, so a list this long may have been cut off.
MAX_FILES = 300
# A commit id, as the request decision accepts one: exactly 40 lower-case hex characters.
COMMIT = re.compile(r"[0-9a-f]{40}")
# A GitHub login, as the request decision accepts one for the review agent.
LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
# A review attestation, as the review agent posts one: a review whose body starts with this heading, and which names
# the commit it reviewed, by an id of at least 7 hex characters, on a line of its own starting "Reviewed `<id>`".
ATTESTATION = re.compile(r"\A\s*## Review attestation[ \t]*\r?\n")
REVIEWED = re.compile(r"^Reviewed `([0-9a-f]{7,40})`", re.M)


class TotalTimeout(Exception):
    """One request took longer than TOTAL_SECONDS."""


class Unreachable(Exception):
    """A request got no status: kind names the failure's type, which is all a step reports of it."""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


def escaped(message: str) -> str:
    """message escaped as GitHub's workflow commands require, so no value can end an annotation or start another."""
    return message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def error(message: str) -> None:
    print(f"::error::{escaped(message)}", flush=True)


def warning(message: str) -> None:
    print(f"::warning::{escaped(message)}", flush=True)


def output(name: str, value: str) -> None:
    # A random delimiter makes any value safe, even one with a newline in it.
    delimiter = f"ghadelim_{uuid.uuid4()}"
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as file:
        file.write(f"{name}<<{delimiter}\n{value}\n{delimiter}\n")


def text(value: object) -> str:
    # As jq's string interpolation: a string as it is, anything else as JSON.
    return value if isinstance(value, str) else json.dumps(value)


def summary(decision: dict[str, Any], requested: str = "requested") -> str:
    """The run summary's line for a finished decision: a fire says what was requested (or, with requested, what is
    happening to the request), and a skip names its reason."""
    if decision.get("decision") == "fire":
        pull_request = decision.get("pull_request")
        number = pull_request.get("number") if isinstance(pull_request, dict) else None
        line = (
            f"Claude review: {requested} ({text(decision.get('kind'))}, by @{text(decision.get('requester'))}, "
            f"pull request #{text(number)})"
        )
    else:
        line = f"Claude review: skipped ({text(decision.get('reason'))})"
    # One line, whatever the decision holds, so it cannot start a workflow command.
    return line.replace("\r", " ").replace("\n", " ")


def report_summary(line: str) -> None:
    """Prints the run summary's line and adds it to the job summary."""
    print(line, flush=True)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as file:
        file.write(line + "\n")


def redacted(text: str, token: str) -> str:
    """text with every copy of token taken out, in case an answer repeats the token it was sent."""
    return text.replace(token, "[token]") if token else text


class NoRedirects(urllib.request.HTTPRedirectHandler):
    # A redirect is an answer to report, not to follow: following it could send the token somewhere else.
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


# urllib.request reads the proxy settings of the environment (http_proxy, https_proxy and no_proxy, in either
# case) by default, but not ALL_PROXY.
opener = urllib.request.build_opener(NoRedirects)


def on_total_timeout(signum: int, frame: FrameType | None) -> NoReturn:
    raise TotalTimeout()


@contextlib.contextmanager
def total_time_limit() -> Iterator[None]:
    """Raises TotalTimeout inside the block once TOTAL_SECONDS have passed. The block can end the limit early with
    signal.setitimer(signal.ITIMER_REAL, 0). Leaving the block ends the limit and puts the previous SIGALRM handler
    back, even if the alarm comes while that happens."""
    previous = signal.signal(signal.SIGALRM, on_total_timeout)
    signal.setitimer(signal.ITIMER_REAL, TOTAL_SECONDS)
    try:
        yield
    finally:
        try:
            signal.setitimer(signal.ITIMER_REAL, 0)
        finally:
            signal.signal(signal.SIGALRM, previous)


def github_headers(token: str) -> dict[str, str]:
    """The headers of a GitHub API request: the token, only ever as a request header, and the API version."""
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def api_get(token: str, path: str) -> urllib.request.Request:
    """A GET request for path in GitHub's REST API."""
    # The URL starts with the runner's GITHUB_API_URL, which no input can change.
    return urllib.request.Request(  # noqa: S310
        f"{os.environ['GITHUB_API_URL']}/{path}", headers=github_headers(token)
    )


def login_of(item: dict[str, Any]) -> str | None:
    """The login of the account in the item's user field, or None if it has none or is not a string."""
    user = item.get("user")
    login = user.get("login") if isinstance(user, dict) else None
    return login if isinstance(login, str) else None


def send(
    request: urllib.request.Request, read_ok_bytes: int | None = None, read_error_bytes: int = 0
) -> tuple[int, bytes]:
    """Sends request once, with no retry and no redirect followed, and returns (status, body) within TOTAL_SECONDS.

    With read_ok_bytes, the body of a 2xx answer is the answer: at most that many bytes of it are read with the time
    limit running, and the answer counts only once it is read, or, for an error answer (whose body is never read),
    once it is closed. Without it, the status is the answer: it counts as soon as it arrives and the body is b"".
    The time limit then ends, unless read_error_bytes asks for the start of an error answer's body, which is read with
    the time limit running; if that read fails, the status stands with an empty body.

    Raises Unreachable if no answer counted: URLError, timeouts, refused or dropped connections, an answer cut off
    before it counted.
    """
    result = None
    try:
        with total_time_limit():
            try:
                with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
                    if read_ok_bytes is None:
                        # Nothing after this can make an answer that arrived look like a failure.
                        result = (response.status, b"")
                        signal.setitimer(signal.ITIMER_REAL, 0)
                    else:
                        result = (response.status, response.read(read_ok_bytes))
            except urllib.error.HTTPError as answer:
                # The status is the answer; a body read below only adds to it.
                result = (answer.code, b"")
                try:
                    if read_ok_bytes is None and read_error_bytes:
                        result = (answer.code, answer.read(read_error_bytes))
                    elif read_ok_bytes is None:
                        signal.setitimer(signal.ITIMER_REAL, 0)
                finally:
                    answer.close()
    except (OSError, http.client.HTTPException, ValueError, TotalTimeout) as failure:
        if result is None:
            # Only the failure's kind is reported.
            reason = getattr(failure, "reason", failure)
            raise Unreachable(type(reason).__name__) from None
        # The answer counted; only what came after it failed or ran out of time, so it stands.
    return result
