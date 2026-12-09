"""The settle job's check: after the settle wait, is a Push request still the last push to a ready pull request, and
does it change what the pull request adds and removes?

Waits SETTLE_MINUTES, then reads the pull request once. Writes the step output decision: the decide job's decision,
passed on as it was written, if the pull request is still open, still not a draft and its head is still the commit
after the push; otherwise a skip with the reason closed, draft or superseded (a newer push), in that order. Anything
but a clear answer is the settle-check-failed skip, with an error annotation saying why.

Then the unchanged-push check: a push that leaves the pull request adding and removing the same lines, at the same
places, as at the reviewed commit is the diff-unchanged skip, which names that commit as reviewed_sha. The reviewed
commit is the one the review agent's last review attestation on the pull request names, when it is the commit before
the push or an ancestor of it. With no such commit (no attestation, one by another account, or one whose commit is not
on that history), or if the pull request's base branch was changed after that review started, the request is passed
on. The review started no earlier than when its commit was made, so a change at or after that time counts. A change
to a file's mode alone does not show in GitHub's comparison, so it is not seen in a file the pull request already
changes.
Anything but a clear and complete answer from GitHub, such as a failed or truncated comparison, passes the request on
too, with a warning annotation saying why: an extra review costs less than a missed one.

Writes the run summary's line for the final decision. The step never fails: it writes the settle-check-failed skip
first, so that if anything below breaks, that skip is what the fire job sees.

Inputs, all environment variables: GITHUB_TOKEN (the job's token, which can only read pull requests, issues and the
repository's contents), DECISION (the decide job's decision), SETTLE_MINUTES (the settle wait), REVIEW_AGENT (the
review agent's login) and the runner's GITHUB_API_URL, GITHUB_REPOSITORY, GITHUB_OUTPUT and GITHUB_STEP_SUMMARY.
Python's standard library only (3.10 features); tests/test_settle.py runs this file.
"""

import json
import os
import re
import time
import urllib.parse
from datetime import datetime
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
    login_of,
    output,
    report_summary,
    send,
    summary,
    warning,
)

FAILED = '{"decision":"skip","reason":"settle-check-failed"}'
SECONDS_PER_MINUTE = 60
# The longest settle wait, in minutes. The settle job's timeout-minutes leaves room for it and the check.
MAX_MINUTES = 30
# The most of an answer's body that is read. A pull request, or a page of its reviews, is far smaller; a larger answer
# is not one.
MAX_BODY_BYTES = 1024 * 1024
# Events are read PAGE_SIZE to a page, as reviews are; this many pages is the most read. A pull request with more is
# not checked.
MAX_EVENT_PAGES = 5

# A whole number of minutes, in ASCII digits.
MINUTES = re.compile(r"[0-9]+")
# The runner's owner/repository, which goes into the URL: each part starts with a letter, digit or underscore, which
# keeps "." and ".." out.
REPOSITORY = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*")
# A hunk header of a unified diff: the hunk's first line and number of lines before the change, then after it, then
# the section heading (the function or block the hunk is in, as git finds it).
HUNK = re.compile(r"@@ -([0-9]+)(?:,([0-9]+))? \+[0-9]+(?:,[0-9]+)? @@(.*)")
# A time as GitHub's REST API gives one, in UTC.
TIME = "%Y-%m-%dT%H:%M:%SZ"


class CheckFailed(Exception):
    """Whether the push was superseded could not be checked; the message says why."""


class Unclear(Exception):
    """Whether the push changed the pull request's changes could not be told; the message says why."""


def skip(reason: str) -> dict[str, Any]:
    return {"decision": "skip", "reason": reason}


def push_request(value: str) -> tuple[dict[str, Any], int, str]:
    """The decide job's decision, its pull request's number and the commit after the push, or CheckFailed."""
    try:
        decision = json.loads(value)
    except ValueError:
        decision = None
    if not isinstance(decision, dict) or decision.get("decision") != "fire" or decision.get("kind") != "push":
        raise CheckFailed("The decision passed to the settle wait is not a Push request")
    pull_request = decision.get("pull_request")
    number = pull_request.get("number") if isinstance(pull_request, dict) else None
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise CheckFailed("The Push request names no pull request")
    head_sha = decision.get("head_sha")
    if not isinstance(head_sha, str) or not COMMIT.fullmatch(head_sha):
        raise CheckFailed("The Push request names no commit after the push, so a newer push cannot be told from it")
    return decision, number, head_sha


def wait_seconds(minutes: str) -> float:
    if not MINUTES.fullmatch(minutes) or int(minutes) > MAX_MINUTES:
        raise CheckFailed(f"The settle-minutes input is not a whole number of minutes from 0 to {MAX_MINUTES}")
    return int(minutes) * SECONDS_PER_MINUTE


def read_json(token: str, path: str, what: str, limit: int) -> Any:
    """The JSON answer to a GET of path, read once, with no retry and no redirect followed, or Unclear. what names the
    answer in messages, and limit is the most of it that is read."""
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    if not REPOSITORY.fullmatch(repository):
        raise CheckFailed("The runner's repository is not a valid owner/repository name")
    try:
        # Read with the time limit running: a 200's body is the answer, so one cut off is not a clear answer.
        status, body = send(api_get(token, f"repos/{repository}/{path}"), read_ok_bytes=limit + 1)
    except Unreachable as failure:
        raise Unclear(f"could not reach GitHub to read {what} ({failure.kind})") from None
    if status != 200:
        raise Unclear(f"GitHub answered HTTP {status} when asked for {what}")
    if len(body) > limit:
        raise Unclear(f"GitHub's answer for {what} was larger than this check reads")
    try:
        return json.loads(body)
    except ValueError:
        raise Unclear(f"GitHub's answer for {what} was not JSON") from None


def read_pull_request(token: str, number: int) -> dict[str, Any]:
    """The pull request as GitHub's REST API gives it, read once, with no retry and no redirect followed, or
    CheckFailed."""
    what = f"pull request #{number}"
    try:
        pull = read_json(token, f"pulls/{number}", what, MAX_BODY_BYTES)
    except Unclear as why:
        message = str(why)
        raise CheckFailed(message[:1].upper() + message[1:]) from None
    head = pull.get("head") if isinstance(pull, dict) else None
    if not (
        isinstance(pull, dict)
        and isinstance(pull.get("state"), str)
        and isinstance(pull.get("draft"), bool)
        and isinstance(head, dict)
        and isinstance(head.get("sha"), str)
    ):
        raise CheckFailed(f"GitHub's answer for {what} was not a pull request")
    return pull


class Attested(NamedTuple):
    """The commit the review agent's last review attestation names, and when the review agent posted it."""

    commit: str
    posted: datetime


def time_of(value: Any) -> datetime | None:
    """A time as GitHub's REST API gives one, or None if value is not one."""
    try:
        return datetime.strptime(value, TIME) if isinstance(value, str) else None
    except ValueError:
        return None


def listed_items(token: str, path: str, items_of: str, max_pages: int) -> list[dict[str, Any]]:
    """Every one of the pull request's items_of (such as "reviews") at path, read PAGE_SIZE to a page, or Unclear if
    there are more than max_pages pages or a page is not a list of objects."""
    what = f"the pull request's {items_of}"
    found: list[dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        items = read_json(token, f"{path}?per_page={PAGE_SIZE}&page={page}", what, MAX_BODY_BYTES)
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise Unclear(f"GitHub's answer was not a page of {what}")
        found.extend(items)
        if len(items) < PAGE_SIZE:
            return found
    raise Unclear(f"the pull request has more {items_of} than the {max_pages * PAGE_SIZE} this check reads")


def attested_commit(token: str, number: int, agent: str) -> Attested | None:
    """The commit the review agent's last review attestation on the pull request names, and when it was posted, or None
    if it posted none, or its last one does not name the commit its review was posted on, so which commit it covered is
    not clear."""
    last = None
    for item in listed_items(token, f"pulls/{number}/reviews", "reviews", MAX_REVIEW_PAGES):
        login = login_of(item)
        body = item.get("body")
        # GitHub logins are not case-sensitive. Only the review agent's attestations count, so another account cannot
        # move the reviewed commit.
        by_agent = login is not None and login.lower() == agent.lower()
        if by_agent and isinstance(body, str) and ATTESTATION.match(body):
            last = item
    if last is None:
        return None
    named = REVIEWED.search(last["body"])
    commit = last.get("commit_id")
    if named is None or not isinstance(commit, str) or not COMMIT.fullmatch(commit):
        return None
    if not commit.startswith(named.group(1)):
        return None
    posted = time_of(last.get("submitted_at"))
    if posted is None:
        raise Unclear("GitHub's answer does not say when the review agent posted its last review attestation")
    return Attested(commit, posted)


def committed(token: str, commit: str) -> datetime:
    """When commit was made, as its committer's time, from GitHub's answer for it, or Unclear."""
    what = f"commit {commit}"
    answer = read_json(token, f"commits/{commit}", what, MAX_BODY_BYTES)
    details = answer.get("commit") if isinstance(answer, dict) else None
    committer = details.get("committer") if isinstance(details, dict) else None
    made = time_of(committer.get("date")) if isinstance(committer, dict) else None
    if made is None:
        raise Unclear(f"GitHub's answer for {what} does not say when it was made")
    return made


def base_changed_since(token: str, number: int, since: datetime) -> bool:
    """Whether the pull request's base branch was changed (it was retargeted) at or after since, from its events, or
    Unclear. Retargeting requests no review, so the pull request's changes against its new base branch were not
    reviewed."""
    for item in listed_items(token, f"issues/{number}/events", "events", MAX_EVENT_PAGES):
        if item.get("event") != "base_ref_changed":
            continue
        retargeted = time_of(item.get("created_at"))
        if retargeted is None:
            raise Unclear("GitHub's answer for the pull request's events does not say when the base branch was changed")
        # GitHub's times are to the second, so a change in the same second as since may have come after it.
        if retargeted >= since:
            return True
    return False


def review_started_by(token: str, attested: Attested) -> datetime:
    """A time no later than the start of the review that posted the attestation: when its commit was made, or when the
    attestation was posted, whichever is earlier. The review read the pull request's changes when it started, after its
    commit was made, and posted the attestation at the end, so a change of base branch while it ran counts too. A
    commit's time is set by whoever made it, so the attestation's own time is the latest this can be."""
    return min(committed(token, attested.commit), attested.posted)


def is_ancestor(token: str, commit: str, descendant: str) -> bool:
    """Whether commit is descendant or one of its ancestors, from GitHub's comparison of the two, or Unclear."""
    if commit == descendant:
        return True
    # Asked this way round, an ancestor gives "behind" and a comparison that lists no files, so the answer stays small
    # however far apart the two commits are.
    what = f"the comparison of commit {descendant} with commit {commit}"
    comparison = read_json(token, f"compare/{descendant}...{commit}", what, MAX_COMPARISON_BYTES)
    status = comparison.get("status") if isinstance(comparison, dict) else None
    if status not in ("ahead", "behind", "diverged", "identical"):
        raise Unclear(f"GitHub's answer for {what} was not a comparison")
    # "behind": descendant has commits that commit has not, and none the other way.
    return status in ("behind", "identical")


class Hunk(NamedTuple):
    """One hunk of a file's patch: where it starts in the file before the change (its first line, counting from 1),
    how many lines of that file it spans, and its text with the line numbers taken out of its header. The section
    heading and the context lines stay in the text: they place the edit."""

    start: int
    length: int
    text: tuple[str, ...]


class Edit(NamedTuple):
    """One run of removed and added lines in a patch: the first line it removes, or for lines only added the line they
    go before, in the file before the change; how many lines it removes; and how many lines it adds."""

    start: int
    removed: int
    added: int


def hunks(patch: str, what: str) -> tuple[Hunk, ...]:
    """A file's patch, hunk by hunk, or Unclear if it cannot be read."""
    if not patch:
        return ()
    found: list[Hunk] = []
    start = length = 0
    text: list[str] = []
    for line in patch.split("\n"):
        # A line of a hunk starts with " ", "+", "-" or "\", so a line starting "@@" is a hunk header.
        if not line.startswith("@@"):
            if not found and not text:
                raise Unclear(f"{what} has a patch that does not start with a hunk header")
            text.append(line)
            continue
        header = HUNK.fullmatch(line)
        if header is None:
            raise Unclear(f"{what} has a patch whose hunk header cannot be read")
        if text:
            found.append(Hunk(start, length, tuple(text)))
        start = int(header.group(1))
        length = 1 if header.group(2) is None else int(header.group(2))
        text = ["@@" + header.group(3)]
    if text:
        found.append(Hunk(start, length, tuple(text)))
    return tuple(found)


def edits(found: tuple[Hunk, ...]) -> list[Edit]:
    """The runs of removed and added lines in a file's hunks, with where each is in the file before the change."""
    runs: list[Edit] = []
    for hunk in found:
        line, _ = lines_of(hunk)
        run: Edit | None = None
        for text in hunk.text[1:]:
            kind = text[:1]
            if kind in ("-", "+"):
                run = run or Edit(line, 0, 0)
                if kind == "-":
                    run = run._replace(removed=run.removed + 1)
                    line += 1
                else:
                    run = run._replace(added=run.added + 1)
                continue
            if kind == "\\":
                # "\ No newline at end of file" is about the line before it, not a line of its own.
                continue
            if run is not None:
                runs.append(run)
                run = None
            line += 1
        if run is not None:
            runs.append(run)
    return runs


def lines_of(hunk: Hunk) -> tuple[int, int]:
    """The lines of the file before the change that a hunk spans, as the first and the one after the last. A hunk that
    spans none sits just after its start line."""
    first = hunk.start if hunk.length else hunk.start + 1
    return first, first + hunk.length


def moved_by(base_edits: list[Edit], hunk: Hunk) -> int:
    """How many lines the base branch's edits moved a pull request's hunk down the file (up, if negative), or Unclear
    if one of them is in the lines the hunk spans, so where the hunk went cannot be told."""
    first, end = lines_of(hunk)
    shift = 0
    for edit in base_edits:
        # Two runs of lines only added, at the same place, are in each other's way: which comes first is not clear.
        same_gap = edit.removed == 0 and hunk.length == 0 and edit.start == first
        if edit.start + edit.removed <= first and not same_gap:
            shift += edit.added - edit.removed
        elif edit.start < end or same_gap:
            raise Unclear("the base branch changed lines that an edit of the pull request spans")
    return shift


class FileChange(NamedTuple):
    """One file of the pull request's changes: its status, the name it had before a rename (None if it was not
    renamed), and its patch's hunks or, when GitHub gives no patch, its contents' id."""

    status: str
    previous: str | None
    content: tuple[Hunk, ...] | str


class Changes(NamedTuple):
    """What the pull request adds and removes at a commit, from GitHub's comparison of the base branch with it: the
    base branch commit the comparison starts from (the merge base), and each changed file by name."""

    merge_base: str
    files: dict[str, FileChange]


def comparison_files(token: str, path: str, what: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """GitHub's comparison at path, and the files it lists, or Unclear if it is not a clear and complete list."""
    comparison = read_json(token, path, what, MAX_COMPARISON_BYTES)
    files = comparison.get("files") if isinstance(comparison, dict) else None
    if not isinstance(comparison, dict) or not isinstance(files, list):
        raise Unclear(f"GitHub's answer for {what} lists no files")
    if len(files) >= MAX_FILES:
        raise Unclear(f"{what} lists {len(files)} files, and GitHub lists at most {MAX_FILES}, so it may be cut off")
    names = set()
    for file in files:
        name = file.get("filename") if isinstance(file, dict) else None
        status = file.get("status") if isinstance(file, dict) else None
        if not isinstance(name, str) or not isinstance(status, str) or name in names:
            raise Unclear(f"GitHub's answer for {what} was not a list of changed files")
        names.add(name)
    return comparison, files


def changes_at(token: str, base: str, commit: str) -> Changes:
    """What the pull request adds and removes at commit, file by file, from GitHub's comparison of the base branch with
    it, or Unclear if that comparison is not clear and complete."""
    what = f"the comparison of the base branch with commit {commit}"
    path = f"compare/{urllib.parse.quote(base, safe='/')}...{commit}"
    comparison, files = comparison_files(token, path, what)
    merge_base = comparison.get("merge_base_commit")
    merge_base_sha = merge_base.get("sha") if isinstance(merge_base, dict) else None
    if not isinstance(merge_base_sha, str) or not COMMIT.fullmatch(merge_base_sha):
        raise Unclear(f"GitHub's answer for {what} names no merge base")
    changes: dict[str, FileChange] = {}
    for file in files:
        patch = file.get("patch")
        contents = file.get("sha")
        # A rename counts as a change, so the name it had goes in too.
        previous = file.get("previous_filename")
        content: tuple[Hunk, ...] | str
        if isinstance(patch, str):
            content = hunks(patch, what)
        elif isinstance(contents, str) and COMMIT.fullmatch(contents):
            # GitHub gives no patch for a binary file or a very large one: its contents' id stands for it, so any
            # change to it, even one a rebase made, counts, and so does any change the base branch made to it.
            content = contents
        else:
            raise Unclear(f"{what} gives neither a patch nor the contents of a changed file")
        changes[file["filename"]] = FileChange(file["status"], previous if isinstance(previous, str) else None, content)
    return Changes(merge_base_sha, changes)


def without_lines(changes: Changes) -> dict[str, FileChange]:
    """The changes with every hunk's line numbers left out, so an edit that only moved up or down the file reads the
    same."""
    return {
        name: file
        if isinstance(file.content, str)
        else file._replace(content=tuple(Hunk(0, 0, hunk.text) for hunk in file.content))
        for name, file in changes.files.items()
    }


def base_edits(token: str, start: str, end: str) -> dict[str, list[Edit] | None]:
    """What the base branch changed from its commit start to its commit end, file by file: the runs of lines it
    changed, or None for a file it added, removed or renamed, or one GitHub gives no patch for, whose lines' moves
    cannot be told. Unclear if the comparison is not clear and complete, or end is not ahead of start on the base
    branch's history, so the comparison is not what the base branch changed."""
    what = f"the comparison of base branch commit {start} with {end}"
    comparison, files = comparison_files(token, f"compare/{start}...{end}", what)
    if comparison.get("status") != "ahead":
        raise Unclear(f"the base branch at {end} is not ahead of the base branch at {start}, so {what} is not clear")
    by_file: dict[str, list[Edit] | None] = {}
    for file in files:
        patch = file.get("patch")
        if file["status"] == "modified" and isinstance(patch, str):
            by_file[file["filename"]] = edits(hunks(patch, what))
            continue
        by_file[file["filename"]] = None
        previous = file.get("previous_filename")
        if isinstance(previous, str):
            by_file[previous] = None
    return by_file


def same_places(token: str, reviewed: Changes, pushed: Changes) -> bool:
    """Whether each hunk of the pull request is at the same place in the file before the change at the reviewed commit
    and at the commit after the push, given what the base branch changed between their merge bases, or Unclear."""
    if reviewed.merge_base == pushed.merge_base:
        base_edits_by_file: dict[str, list[Edit] | None] = {}
    else:
        base_edits_by_file = base_edits(token, reviewed.merge_base, pushed.merge_base)
    for name, file in reviewed.files.items():
        if isinstance(file.content, str):
            # Only the contents' id stands for this file, and it does not say whether the pull request still makes the
            # base branch's change to it or now undoes it. So any change the base branch made to it cannot be told.
            if name in base_edits_by_file or (file.previous is not None and file.previous in base_edits_by_file):
                raise Unclear(f"the base branch changed {name}, which GitHub gives no patch for")
            continue
        after = pushed.files[name].content
        if isinstance(after, str):
            return False
        # The hunks' start lines are in the file before the pull request's change: the one it renamed, if it did.
        file_base_edits = base_edits_by_file.get(file.previous or name, [])
        if file_base_edits is None:
            raise Unclear(f"the base branch added, removed or renamed {name}, or GitHub gives no patch for it")
        for old, new in zip(file.content, after, strict=True):
            if new.start != old.start + moved_by(file_base_edits, old):
                return False
    return True


def unchanged(token: str, decision: dict[str, Any], number: int, head_sha: str, pull: dict[str, Any]) -> str | None:
    """The reviewed commit, if the push leaves the pull request adding and removing what it did there, or None, or
    Unclear."""
    before = decision.get("before_sha")
    if not isinstance(before, str) or not COMMIT.fullmatch(before):
        print("The Push request names no commit before the push, so there is no reviewed commit to compare with")
        return None
    agent = os.environ.get("REVIEW_AGENT", "")
    if not LOGIN.fullmatch(agent):
        raise Unclear("the review agent's login is not a GitHub login, so its review attestations cannot be found")
    base = pull.get("base")
    base_ref = base.get("ref") if isinstance(base, dict) else None
    if not isinstance(base_ref, str) or not base_ref:
        raise Unclear("the pull request names no base branch")
    attested = attested_commit(token, number, agent)
    if attested is None:
        print("No review attestation by the review agent names the commit it reviewed, so none is compared with")
        return None
    if base_changed_since(token, number, review_started_by(token, attested)):
        print("The pull request's base branch was changed after the last review started, so its changes are new")
        return None
    if not is_ancestor(token, attested.commit, before):
        print(f"The last reviewed commit, {attested.commit}, is not the commit before the push or an ancestor of it")
        return None
    reviewed = changes_at(token, base_ref, attested.commit)
    pushed = changes_at(token, base_ref, head_sha)
    if without_lines(reviewed) != without_lines(pushed):
        return None
    # The same edits, but each must also be where it was: the same lines around it can appear more than once in a
    # function, so the lines a base branch update added or removed above it are the only move allowed.
    return attested.commit if same_places(token, reviewed, pushed) else None


def settle(token: str, value: str, minutes: str) -> dict[str, Any]:
    decision, number, head_sha = push_request(value)
    seconds = wait_seconds(minutes)
    # An empty token stops here, before the wait, so it never reaches a request.
    if not token:
        raise CheckFailed("The settle job has no token to read the pull request with")
    time.sleep(seconds)
    pull = read_pull_request(token, number)
    if pull["state"] != "open":
        return skip("closed")
    if pull["draft"]:
        return skip("draft")
    if pull["head"]["sha"] != head_sha:
        return skip("superseded")
    try:
        reviewed = unchanged(token, decision, number, head_sha, pull)
        if reviewed is not None:
            # The commit compared with, so the self-test checks the skip against it, not a later attestation's commit.
            return {**skip("diff-unchanged"), "reviewed_sha": reviewed}
    except Unclear as why:
        warning(f"Could not tell whether the push changed the pull request: {why}; the review is requested")
    except Exception as failure:  # noqa: BLE001 Anything unexpected sends the request: a missed review costs more.
        warning(
            f"Could not tell whether the push changed the pull request ({type(failure).__name__}); "
            "the review is requested"
        )
    return decision


try:
    output("decision", FAILED)
    value = os.environ.get("DECISION", "")
    try:
        final = settle(os.environ.get("GITHUB_TOKEN", ""), value, os.environ.get("SETTLE_MINUTES", ""))
    except CheckFailed as failure:
        error(f"{failure}; no review was requested")
        final = json.loads(FAILED)
    report_summary(summary(final))
    # A fire is passed on as the decide job wrote it. It is written last, so a failure before it leaves the skip.
    output("decision", value if final.get("decision") == "fire" else json.dumps(final, separators=(",", ":")))
except Exception as failure:  # noqa: BLE001 The settle-check-failed skip, written first, stands.
    error(f"Could not check whether the push was superseded ({type(failure).__name__}); no review was requested")
