"""The self-test's verify step: checks that the review workflow requested a review from the stub routine, then, for a
comment command, that the comment got the review workflow's 👀 reaction, then waits for the stub's reply on the pull
request.

A push that the review workflow's settle wait skipped (superseded by a newer push, its pull request made a draft or
closed during the wait, or unchanged since the last reviewed commit) passes with a notice and no reply to wait for. The
skip passes only when the settle job's own decision (SETTLE_DECISION) is that skip, so the same skip from the decide
job fails. Then the pull request (PULL_REQUEST_NUMBER) is read once. A superseded, draft or closed skip passes only
when it is in the state the skip names: its head is no longer the commit after the push (PUSHED_COMMIT), it is a draft,
or it is not open. So a settle wait that skips every push as superseded, draft or closed fails. An unchanged push
passes only when what its skip implies holds, whatever the pull request's state now: the reviewed commit the settle
job's skip names is named by a review attestation by the review agent (REVIEW_AGENT), is the commit before the push
(BEFORE_COMMIT) or an ancestor of it, and the pull request adds and removes the same lines there as at the commit after
the push, line numbers aside. So a settle wait that skips a push that changed code fails, however the push was made,
and a review posted after the settle job does not fail a correct skip.

Otherwise passes only when a comment on the pull request, by the stub routine's account (REPLY_AUTHOR), contains the
marker `integration-test: received` and this run attempt's link (`<server>/<repo>/actions/runs/<id>/attempts/<n>`),
which the review request includes and the stub echoes back. For a comment command, the comment that started the run
(COMMENT_ID) must also have an `eyes` reaction by REACTION_AUTHOR within REACTION_WAIT_SECONDS. Fails with one error
annotation that says what went wrong: no account to expect, the review workflow decided not to request a review
(naming the skip reason), the request was not of the kind the event makes, the request was not sent, the decision is
not for the comment that started the run, no 👀 reaction came in time, or no reply came within WAIT_SECONDS (saying
how many comments were read and how many carried the marker and this attempt's link but came from another author).

Inputs, all environment variables: DECISION, SETTLE_DECISION and SENT (the review workflow's outputs), EVENT_NAME and
EVENT_ACTION (the event that started the run), PULL_REQUEST_NUMBER, BEFORE_COMMIT and PUSHED_COMMIT (a push's pull
request and the commits before and after the push), COMMENT_ID (the id of the comment that started a comment
command's run), REVIEW_AGENT (the review workflow's review agent), REPLY_AUTHOR (the login the stub routine posts
as), REACTION_AUTHOR (the login the review workflow's react job reacts as), GITHUB_TOKEN (the job's token, which only
reads comments, reactions, pull requests and their reviews, and the repository's contents) and the runner's
GITHUB_API_URL, GITHUB_REPOSITORY, GITHUB_SERVER_URL, GITHUB_RUN_ID, GITHUB_RUN_ATTEMPT, GITHUB_OUTPUT and
GITHUB_STEP_SUMMARY.
Python's standard library only (3.10 features); tests/test_verify.py runs this file.
"""

import json
import os
import re
import sys
import time
import urllib.parse
from typing import Any, NamedTuple

from helpers import (
    ATTESTATION,
    COMMIT,
    LOGIN,
    MAX_COMPARISON_BYTES,
    MAX_FILES,
    MAX_REVIEW_PAGES,
    PAGE_SIZE,
    REVIEWED,
    Unreachable,
    api_get,
    error,
    escaped,
    login_of,
    send,
    warning,
)

# How long to wait for the stub's reply in all, and between two reads of the comments, in seconds.
WAIT_SECONDS = 300
POLL_SECONDS = 15
# How long to wait for a comment command's 👀 reaction in all, and between two reads of the reactions, in seconds. The
# review workflow's react job has finished before this step starts, so the reaction is normally there at once.
REACTION_WAIT_SECONDS = 60
REACTION_POLL_SECONDS = 5
# The reaction the review workflow's react job adds, as GitHub's reactions API names it.
REACTION = "eyes"
# The text the stub's reply starts with, as its prompt asks.
MARKER = "integration-test: received"
# Comments and reactions are read PAGE_SIZE to a page; this many pages is the most read each time.
MAX_PAGES = 30
# The most of a page's body that is read. A larger answer is not read as a page.
MAX_BODY_BYTES = 8 * 1024 * 1024
# A hunk header: the line numbers, then the section heading, which is kept.
HUNK = re.compile(r"@@ -[0-9]+(?:,[0-9]+)? \+[0-9]+(?:,[0-9]+)? @@(.*)")

# A run attempt's link, as the review workflow's decide job writes it and the request decision accepts it.
RUN_URL = re.compile(r"https://[A-Za-z0-9.-]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/runs/[0-9]+/attempts/[0-9]+")
# A comment's id, which goes into a URL, so anything but ASCII digits is refused.
COMMENT_ID_PATTERN = re.compile(r"[0-9]+")
# The kind of review request each event the self-test runs on makes, by the event's name and action.
KINDS = {
    ("pull_request", "opened"): "opened",
    ("pull_request", "reopened"): "opened",
    ("pull_request", "ready_for_review"): "marked-ready",
    ("pull_request", "review_requested"): "requested-reviewer",
    ("pull_request", "synchronize"): "push",
    ("issue_comment", "created"): "comment-command",
}
# HTTP statuses that reading the comments again cannot fix: the token or the pull request is wrong.
REFUSED = (401, 403, 404)
# The skips the settle wait makes of a push: a newer push superseded it, the pull request was made a draft or closed
# during the wait, or the push left the pull request adding and removing what it did at the last reviewed commit, such
# as a clean rebase. They are the review workflow working as designed, and pass, but only when the settle job made them:
# the decide job also skips a draft or closed pull request, and for a push the self-test tests, that is a fault.
SETTLED = ("superseded", "draft", "closed", "diff-unchanged")
# What happens next after each settle skip, for the notice.
NOT_REVIEWED = {
    "superseded": "a newer push came, whose run is tested unless its own request is skipped too",
    "draft": "the pull request was made a draft, and is reviewed again when it is marked ready",
    "closed": "the pull request was closed",
    "diff-unchanged": "the push changed nothing the last review did not already cover, such as a clean rebase",
}


class Failed(Exception):
    """The self-test failed; the message says why."""


class NotReviewed(Exception):
    """The settle wait skipped the push, by design, so there is no reply to wait for. decision is the settle job's
    skip, and reason the reason it gives."""

    def __init__(self, decision: dict[str, Any]) -> None:
        super().__init__(decision["reason"])
        self.decision = decision
        self.reason: str = decision["reason"]


class Unread(Exception):
    """The comments or reactions could not be read this time; the message says why."""


class Tally:
    """What the reads of the comments have seen, for the timeout's message and for noticing each near-match once."""

    def __init__(self) -> None:
        self.read = 0  # comments read in the last pass over the pages
        self.ignored: set[Any] = set()  # near-matches from another author, by comment id, across all passes


def reply_author() -> str:
    """The login the stub routine posts as. Anyone can comment on a public pull request, so a copy of the marker from
    another account is not the stub's reply; an empty login would accept everyone, so it is an error."""
    login = os.environ.get("REPLY_AUTHOR", "").strip()
    if not login:
        raise Failed(
            "REPLY_AUTHOR is empty or missing, so there is no account whose reply to accept: "
            "set it to the login the stub routine posts as in the self-test workflow"
        )
    return login


def run_url() -> str:
    """This run attempt's link. A re-run has the same run id and a new attempt, so only the attempt's link tells a reply
    to this attempt from a reply to an earlier one."""
    url = "{}/{}/actions/runs/{}/attempts/{}".format(
        os.environ.get("GITHUB_SERVER_URL", ""),
        os.environ.get("GITHUB_REPOSITORY", ""),
        os.environ.get("GITHUB_RUN_ID", ""),
        os.environ.get("GITHUB_RUN_ATTEMPT", ""),
    )
    if not RUN_URL.fullmatch(url):
        raise Failed("Cannot work out this run's link from the runner's variables, so no reply can be matched to it")
    return url


def reaction_author() -> str:
    """The login the review workflow's react job adds the 👀 reaction as. Anyone can react to a comment, so a 👀 from
    another account is not the review workflow's; an empty login would accept everyone, so it is an error."""
    login = os.environ.get("REACTION_AUTHOR", "").strip()
    if not login:
        raise Failed(
            "REACTION_AUTHOR is empty or missing, so there is no account whose 👀 reaction to accept: "
            "set it to the login the review workflow's react job reacts as in the self-test workflow"
        )
    return login


def parsed(text: str) -> Any:
    """The JSON value of text, or None if it is not JSON."""
    try:
        return json.loads(text)
    except ValueError:
        return None


def requested_pull_request(
    decision: str, sent: str, name: str, action: str, settle_decision: str
) -> tuple[int, dict[str, Any]]:
    """The number of the pull request a review was requested for, and the decision, or Failed if none was, or it was
    not the kind of request the event makes. NotReviewed if the settle job skipped the push by design: the settle
    job's own decision, settle_decision, must be the same skip."""
    expected = KINDS.get((name, action))
    if expected is None:
        raise Failed(f"The self-test does not test a {name or '(missing)'} event with the action {action!r}")
    value = parsed(decision)
    if not isinstance(value, dict) or value.get("decision") not in ("fire", "skip"):
        raise Failed("The review workflow gave no decision to request a review: see its decide job")
    if value["decision"] == "skip":
        reason = value.get("reason")
        if expected == "push" and reason in SETTLED and parsed(settle_decision) == value:
            raise NotReviewed(value)
        raise Failed(f"The review workflow decided not to request a review ({reason}): see its decide job")
    kind = value.get("kind")
    if kind != expected:
        raise Failed(
            f"The review workflow decided to request a review of the wrong kind ({kind}): a {action} event makes a "
            f"{expected} request. See its decide job"
        )
    if sent != "true":
        raise Failed(
            "The review workflow decided to request a review, but the request was not sent to the stub routine: "
            "see the error in its fire job. If its fire job was cancelled, the request may have been replaced by a "
            "newer request"
        )
    pull_request = value.get("pull_request")
    number = pull_request.get("number") if isinstance(pull_request, dict) else None
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise Failed("The review workflow's decision has no pull request number, so its comments cannot be read")
    return number, value


def triggering_comment(decision: dict[str, Any]) -> str:
    """The id of the comment that started this run, as digits, or Failed if it is not known or the decision is about
    another comment."""
    comment = os.environ.get("COMMENT_ID", "")
    if not COMMENT_ID_PATTERN.fullmatch(comment):
        raise Failed(
            "COMMENT_ID is empty or not a number, so the comment whose 👀 reaction to check is not known: "
            "set it to the id of the comment that started the run in the self-test workflow"
        )
    value = decision.get("comment_id")
    if isinstance(value, bool) or not isinstance(value, int) or str(value) != comment:
        raise Failed(
            f"The review workflow's decision is for comment {value!r}, not the comment that started this run "
            f"({comment}): see its decide job"
        )
    return comment


def listing_page(token: str, path: str, what: str, noun: str) -> list[Any]:
    """One page of a GitHub listing at path, such as a pull request's comments. what names the listing in messages,
    and noun its items."""
    try:
        status, body = send(api_get(token, path), read_ok_bytes=MAX_BODY_BYTES + 1)
    except Unreachable as failure:
        raise Unread(f"Could not reach GitHub to read {what} ({failure.kind})") from None
    if status in REFUSED:
        raise Failed(f"GitHub answered HTTP {status} when asked for {what}: check the job's token")
    if status != 200:
        raise Unread(f"GitHub answered HTTP {status} when asked for {what}")
    try:
        items = json.loads(body) if len(body) <= MAX_BODY_BYTES else None
    except ValueError:
        items = None
    if not isinstance(items, list):
        raise Unread(f"GitHub's answer was not a page of {noun}")
    return items


def read_json(token: str, path: str, what: str, limit: int = MAX_BODY_BYTES) -> Any:
    """The JSON answer to a GET of the repository's path, read once, or Failed. what names the answer in messages, and
    limit is the most of it that is read: a larger answer reads as None."""
    request = api_get(token, f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}")
    try:
        status, body = send(request, read_ok_bytes=limit + 1)
    except Unreachable as failure:
        raise Failed(f"Could not reach GitHub to read {what} ({failure.kind}), to check the settle skip") from None
    if status != 200:
        raise Failed(f"GitHub answered HTTP {status} when asked for {what}, to check the settle skip")
    return parsed(body.decode("utf-8", "replace")) if len(body) <= limit else None


def attested_commits(token: str, number: str, agent: str) -> set[str]:
    """Every commit a review attestation by the review agent on the pull request names, when it is the commit that
    review was posted on. The same rule as the settle job's for one attestation."""
    what = "the pull request's reviews"
    found: set[str] = set()
    for page in range(1, MAX_REVIEW_PAGES + 1):
        items = read_json(token, f"pulls/{number}/reviews?per_page={PAGE_SIZE}&page={page}", what)
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise Failed(f"GitHub's answer was not a page of {what}, so the settle skip cannot be checked")
        for item in items:
            login = login_of(item)
            body = item.get("body")
            commit = item.get("commit_id")
            # GitHub logins are not case-sensitive.
            if login is None or login.lower() != agent.lower() or not isinstance(body, str):
                continue
            named = REVIEWED.search(body) if ATTESTATION.match(body) else None
            if named and isinstance(commit, str) and COMMIT.fullmatch(commit) and commit.startswith(named.group(1)):
                found.add(commit)
        if len(items) < PAGE_SIZE:
            return found
    raise Failed(f"The pull request has more reviews than the {MAX_REVIEW_PAGES * PAGE_SIZE} this check reads")


class FileChange(NamedTuple):
    """One file of the pull request's changes: its status, the name it had before a rename (None if it was not
    renamed), and its patch with the line numbers taken out of each hunk header, or its contents' id when GitHub gives
    no patch."""

    status: Any
    previous: Any
    content: Any


def pull_request_changes(token: str, base: str, commit: str) -> dict[str, FileChange]:
    """What the pull request adds and removes at commit, file by file, from GitHub's comparison of the base branch with
    it, line numbers aside. Failed if the comparison is not clear and complete."""
    what = f"the comparison of the base branch with commit {commit}"
    path = f"compare/{urllib.parse.quote(base, safe='/')}...{commit}"
    comparison = read_json(token, path, what, MAX_COMPARISON_BYTES)
    files = comparison.get("files") if isinstance(comparison, dict) else None
    if not isinstance(files, list) or not all(isinstance(file, dict) for file in files):
        raise Failed(f"GitHub's answer for {what} lists no files, so the settle skip cannot be checked")
    if len(files) >= MAX_FILES:
        raise Failed(f"{what} lists {len(files)} files, the most GitHub lists, so the settle skip cannot be checked")
    changes: dict[str, FileChange] = {}
    for file in files:
        patch = file.get("patch")
        if isinstance(patch, str):
            lines = patch.split("\n")
            for index, line in enumerate(lines):
                if line.startswith("@@"):
                    header = HUNK.fullmatch(line)
                    if header is None:
                        raise Failed(f"{what} has a hunk header that cannot be read, so the skip cannot be checked")
                    lines[index] = "@@" + header.group(1)
            content: Any = "\n".join(lines)
        else:
            content = file.get("sha")
        changes[str(file.get("filename"))] = FileChange(file.get("status"), file.get("previous_filename"), content)
    return changes


def unchanged_push(token: str, number: str, pull: dict[str, Any], pushed: str, decision: dict[str, Any]) -> None:
    """Failed unless what a diff-unchanged skip implies holds: the reviewed commit the skip names (decision's
    reviewed_sha) is named by a review attestation by the review agent, is the commit before the push or an ancestor of
    it, and the pull request adds and removes the same lines there as at the commit after the push, line numbers aside.
    The skip's own commit is checked, not the last attestation's, so a review posted after the settle job does not fail
    a correct skip. Weaker than the settle job's check, which also compares where each edit is, so a skip it made
    rightly always passes; a skip of a push that changed code does not."""
    before = os.environ.get("BEFORE_COMMIT", "")
    # GitHub gives a commit of all zeros when there was no commit before the push.
    if not COMMIT.fullmatch(before) or before == "0" * 40:
        raise Failed("BEFORE_COMMIT is not a commit id, so the diff-unchanged skip cannot be checked")
    agent = os.environ.get("REVIEW_AGENT", "")
    if not LOGIN.fullmatch(agent):
        raise Failed("REVIEW_AGENT is not a GitHub login, so the diff-unchanged skip cannot be checked")
    reviewed = decision.get("reviewed_sha")
    if not isinstance(reviewed, str) or not COMMIT.fullmatch(reviewed):
        raise Failed(
            "The settle wait's diff-unchanged skip names no reviewed commit, so the skip cannot be checked: "
            "see its settle job"
        )
    base = pull.get("base")
    base_ref = base.get("ref") if isinstance(base, dict) else None
    if not isinstance(base_ref, str) or not base_ref:
        raise Failed(f"Pull request #{number} names no base branch, so the diff-unchanged skip cannot be checked")
    if reviewed not in attested_commits(token, number, agent):
        raise Failed(
            f"The settle wait skipped the push as diff-unchanged, but no review attestation by @{agent} names the "
            f"commit it compared with, {reviewed}, so that commit was not reviewed: see its settle job"
        )
    if reviewed != before:
        # Asked this way round, an ancestor gives "behind" and a comparison with no files.
        what = f"the comparison of commit {before} with commit {reviewed}"
        comparison = read_json(token, f"compare/{before}...{reviewed}", what, MAX_COMPARISON_BYTES)
        status = comparison.get("status") if isinstance(comparison, dict) else None
        if status not in ("ahead", "behind", "diverged", "identical"):
            raise Failed(f"GitHub's answer for {what} was not a comparison, so the settle skip cannot be checked")
        if status not in ("behind", "identical"):
            raise Failed(
                f"The settle wait skipped the push as diff-unchanged, but the reviewed commit, {reviewed}, is not "
                f"the commit before the push, {before}, or an ancestor of it: see its settle job"
            )
    if pull_request_changes(token, base_ref, reviewed) != pull_request_changes(token, base_ref, pushed):
        raise Failed(
            f"The settle wait skipped the push as diff-unchanged, but the pull request's changes at {pushed} are not "
            f"those at the reviewed commit, {reviewed}: see its settle job"
        )


def settled_state(token: str, decision: dict[str, Any]) -> None:
    """Failed unless the pull request is as the settle skip's reason says. Read once. For a superseded, draft or closed
    skip, it must be in that state: the skip was made after the same read by the settle job, and a pull request does
    not leave these states by itself. A diff-unchanged skip is checked by what it implies instead, because a push, a
    draft or a close after the settle job's read leaves the state it was made in. decision is the settle job's
    decision, which for a diff-unchanged skip names the reviewed commit it compared with."""
    reason = decision["reason"]
    number = os.environ.get("PULL_REQUEST_NUMBER", "")
    pushed = os.environ.get("PUSHED_COMMIT", "")
    if not re.fullmatch(r"[1-9][0-9]*", number):
        raise Failed("PULL_REQUEST_NUMBER is not a pull request number, so the settle skip cannot be checked")
    if not COMMIT.fullmatch(pushed):
        raise Failed("PUSHED_COMMIT is not a commit id, so the settle skip cannot be checked")
    what = f"pull request #{number}"
    pull = read_json(token, f"pulls/{number}", what)
    head = pull.get("head") if isinstance(pull, dict) else None
    if not isinstance(pull, dict) or not isinstance(head, dict):
        raise Failed(f"GitHub's answer for {what} was not a pull request, so the settle skip cannot be checked")
    if reason == "diff-unchanged":
        unchanged_push(token, number, pull, pushed, decision)
        return
    holds = {
        "superseded": head.get("sha") != pushed,
        "draft": pull.get("draft") is True,
        "closed": pull.get("state") != "open",
    }
    if not holds.get(reason, False):
        raise Failed(
            f"The settle wait skipped the push as {reason}, but {what} is not in that state "
            f"(state {pull.get('state')!r}, draft {pull.get('draft')!r}, head {head.get('sha')!r}): see its settle job"
        )


def comments_page(token: str, number: int, page: int) -> list[Any]:
    path = f"repos/{os.environ['GITHUB_REPOSITORY']}/issues/{number}/comments?per_page={PAGE_SIZE}&page={page}"
    return listing_page(token, path, "the pull request's comments", "comments")


def reactions_page(token: str, comment: str, page: int) -> list[Any]:
    # Only the 👀 reactions, so a comment with many other reactions needs no more pages.
    path = (
        f"repos/{os.environ['GITHUB_REPOSITORY']}/issues/comments/{comment}/reactions"
        f"?content={REACTION}&per_page={PAGE_SIZE}&page={page}"
    )
    return listing_page(token, path, "the comment's reactions", "reactions")


def find_reaction(
    token: str, comment: str, author: str, deadline: float, ignored_ids: set[Any]
) -> dict[str, Any] | None:
    """The first 👀 reaction on the comment by `author` (compared without regard to case). A 👀 by anyone else is
    counted in ignored_ids, by its id. Stops looking at the deadline, even part way through the pages."""
    for page in range(1, MAX_PAGES + 1):
        reactions = reactions_page(token, comment, page)
        for found in reactions:
            if not isinstance(found, dict) or found.get("content") != REACTION:
                continue
            login = login_of(found)
            if login is not None and login.casefold() == author.casefold():
                return found
            ignored_ids.add(found.get("id", len(ignored_ids)))
        if len(reactions) < PAGE_SIZE or time.monotonic() >= deadline:
            break
    return None


def wait_for_reaction(token: str, comment: str, author: str) -> dict[str, Any]:
    deadline = time.monotonic() + REACTION_WAIT_SECONDS
    ignored_ids: set[Any] = set()
    problem = ""
    while True:
        try:
            found = find_reaction(token, comment, author, deadline, ignored_ids)
            problem = ""
        except Unread as failure:
            found = None
            problem = str(failure)
        if found is not None:
            return found
        if time.monotonic() + REACTION_POLL_SECONDS > deadline:
            break
        time.sleep(REACTION_POLL_SECONDS)
    message = (
        f"No 👀 reaction from @{author} on comment {comment} within {REACTION_WAIT_SECONDS:g} seconds, so the review "
        f"workflow did not acknowledge the comment command: see the warning in its react job. Of the comment's 👀 "
        f"reactions, {len(ignored_ids)} from other accounts were not counted"
    )
    if problem:
        message += f". The last read of the reactions failed: {problem}"
    raise Failed(message)


def write_summary(text: str, failure_note: str = "") -> None:
    """Appends text to the job summary, if there is one. If it cannot be written, a warning says so, with failure_note
    added."""
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        try:
            with open(summary, "a", encoding="utf-8") as file:
                file.write(text)
        except OSError as failure:
            warning(f"Could not write the job summary ({type(failure).__name__}){failure_note}")


def report_reaction(found: dict[str, Any], comment: str) -> None:
    login = login_of(found)
    who = f"@{login}" if login is not None else "an unknown account"
    text = f"The comment command, comment {comment}, has the 👀 reaction from {who}"
    print(f"::notice title=Comment command reacted to::{escaped(text)}", flush=True)
    # The login is GitHub's, from the reaction, and goes in code formatting so it cannot add Markdown.
    write_summary(f"Self-test: the comment command, comment {comment}, has the 👀 reaction from `{who}`.\n\n")


def find_reply(
    token: str, number: int, url: str, author: str, deadline: float, tally: Tally
) -> dict[str, Any] | None:
    """The first comment on the pull request by `author` (compared without regard to case) that holds the marker and
    this run attempt's link, not a longer number. A comment that holds both but is by someone else is counted in
    tally and noticed once. Stops looking at the deadline, even part way through the pages."""
    names_this_run = re.compile(re.escape(url) + r"(?![0-9])")
    tally.read = 0
    for page in range(1, MAX_PAGES + 1):
        comments = comments_page(token, number, page)
        for comment in comments:
            if not isinstance(comment, dict):
                continue
            tally.read += 1
            found: dict[str, Any] = comment
            body = found.get("body")
            if not (isinstance(body, str) and MARKER in body and names_this_run.search(body)):
                continue
            login = login_of(found)
            if login is not None and login.casefold() == author.casefold():
                return found
            key = found.get("id", len(tally.ignored))
            if key not in tally.ignored:
                tally.ignored.add(key)
                # The login and the association come from the comment, so they are untrusted: escaped, and quoted.
                who = f"@{login}" if login is not None else "an unknown author"
                association = found.get("author_association")
                print(
                    "::notice title=Reply ignored::"
                    + escaped(
                        f"A comment with the marker and this attempt's link is by {who} (association {association}), "
                        f"not by the expected author @{author}, so it is ignored"
                    ),
                    flush=True,
                )
        if len(comments) < PAGE_SIZE or time.monotonic() >= deadline:
            break
    return None


def wait_for_reply(token: str, number: int, url: str, author: str) -> dict[str, Any]:
    deadline = time.monotonic() + WAIT_SECONDS
    tally = Tally()
    problem = ""
    while True:
        try:
            reply = find_reply(token, number, url, author, deadline, tally)
            problem = ""
        except Unread as failure:
            reply = None
            problem = str(failure)
        if reply is not None:
            return reply
        if time.monotonic() + POLL_SECONDS > deadline:
            break
        time.sleep(POLL_SECONDS)
    count = len(tally.ignored)
    message = (
        f"No reply from the stub routine within {WAIT_SECONDS:g} seconds: no comment on pull request #{number} by "
        f"@{author} contains `{MARKER}` and this run attempt's link, {url}. The last read took {tally.read} "
        f"{'comment' if tally.read == 1 else 'comments'} from the pull request, and in all {count} with the marker "
        f"and this attempt's link were ignored for being from another author. Check that the stub routine's prompt "
        f"asks it to post that comment, that it posts as @{author}, and "
        "that it can comment on this repository (see Self-test in the README)"
    )
    if problem:
        message += f". The last read of the comments failed: {problem}"
    raise Failed(message)


def report(reply: dict[str, Any]) -> None:
    login = login_of(reply)
    author = f"@{login}" if login is not None else "an unknown author"
    body = str(reply.get("body", ""))
    print(f"::notice title=Stub routine replied::{escaped(f'Reply from {author}: {body}')}", flush=True)
    # The summary is Markdown, not read as workflow commands. The fence is longer than any run of tildes in the reply.
    fence = "~" * max([3, *(len(run) + 1 for run in re.findall("~+", body))])
    # If the summary cannot be written, the reply was still found, so the test passed; only its record is missing.
    write_summary(
        f"Self-test: passed. The stub routine's reply, from {author}:\n\n{fence}\n{body}\n{fence}\n",
        "; the test passed",
    )


try:
    author = reply_author()
    url = run_url()
    token = os.environ.get("GITHUB_TOKEN", "")
    number, decision = requested_pull_request(
        os.environ.get("DECISION", ""),
        os.environ.get("SENT", ""),
        os.environ.get("EVENT_NAME", ""),
        os.environ.get("EVENT_ACTION", ""),
        os.environ.get("SETTLE_DECISION", ""),
    )
    if decision.get("kind") == "comment-command":
        comment = triggering_comment(decision)
        report_reaction(wait_for_reaction(token, comment, reaction_author()), comment)
    report(wait_for_reply(token, number, url, author))
except NotReviewed as skipped:
    try:
        settled_state(token, skipped.decision)
    except Failed as failure:
        error(str(failure))
        sys.exit(1)
    text = f"The settle wait skipped the push ({skipped}), so it was not reviewed: {NOT_REVIEWED[skipped.reason]}"
    print(f"::notice title=Push not reviewed::{escaped(text)}", flush=True)
    write_summary(f"Self-test: passed. The push was not reviewed ({skipped}): the settle wait skipped it, by design.\n")
except Failed as failure:
    error(str(failure))
    sys.exit(1)
except Exception as failure:  # noqa: BLE001 Anything unexpected is reported by its kind only.
    error(f"The self-test's check broke ({type(failure).__name__})")
    sys.exit(1)
