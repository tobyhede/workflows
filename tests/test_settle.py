"""The settle job's check: after the settle wait, is a Push request still the last push to a ready pull request?"""

import json
import re
import time
import unittest
from typing import ClassVar

from harness import (
    StubServer,
    _yq,
    closed_port_url,
    compact,
    run_step,
    run_step_as_written,
    step_file_copy,
    step_file_path,
    step_script,
)

TOKEN = "ghs_unitTestSettleTokenThatMustNeverBePrinted01"
HEAD = "2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d5e"
NEWER = "3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d5e6f"
BEFORE = "1111111111111111111111111111111111111111"
PULL_PATH = "/repos/cipherstash/example/pulls/42"


def reviews_path(page):
    """A page of the pull request's reviews, which the unchanged-push check reads after the pull request."""
    return f"/repos/cipherstash/example/pulls/42/reviews?per_page=100&page={page}"


REVIEWS_PATH = reviews_path(1)
NO_REVIEWS = (200, "[]")
PUSH = {
    "decision": "fire",
    "kind": "push",
    "requester": "octocat",
    "pull_request": {"number": 42, "url": "https://github.com/cipherstash/example/pull/42"},
    "react": False,
    "before_sha": BEFORE,
    "head_sha": HEAD,
    "text": "Review pull request #42 in cipherstash/example: https://github.com/cipherstash/example/pull/42\n\n"
    "Kind of review request: push.",
}


def pull_request(state="open", draft=False, head=HEAD):
    return (
        200,
        json.dumps({"number": 42, "state": state, "draft": draft, "head": {"sha": head}, "base": {"ref": "main"}}),
    )


def inputs(**overrides):
    env = {"GITHUB_TOKEN": TOKEN, "DECISION": compact(PUSH), "SETTLE_MINUTES": "0", "REVIEW_AGENT": "cipherstash-agent"}
    env.update(overrides)
    return env


class SettleTest(unittest.TestCase):
    def settle(self, routes=None, api_url=None, substitutions=None, **overrides):
        with StubServer(routes) as stub:
            result = run_step(
                "settle", "check", inputs(**overrides), api_url=api_url or stub.url, substitutions=substitutions
            )
        self.stub = stub
        # The settle job never fails: every outcome is a decision.
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(TOKEN, result.everything(), "the job's token was printed or written to an output")
        return result

    def decision(self, result):
        return json.loads(result.outputs["decision"])

    def assert_failed(self, result, message):
        self.assertEqual(self.decision(result), {"decision": "skip", "reason": "settle-check-failed"})
        self.assertEqual(len(result.errors()), 1, result.stdout)
        self.assertIn(message, result.errors()[0])
        self.assertIn("no review was requested", result.errors()[0])
        self.assertEqual(result.summary, "Claude review: skipped (settle-check-failed)\n")


class GivenThePullRequestIsUnchanged(SettleTest):
    def test_the_push_request_is_passed_on(self):
        result = self.settle({PULL_PATH: pull_request(), REVIEWS_PATH: NO_REVIEWS})
        self.assertEqual(self.decision(result), PUSH)
        self.assertEqual(result.errors(), [])
        self.assertEqual(result.warnings(), [])
        self.assertEqual(result.summary, "Claude review: requested (push, by @octocat, pull request #42)\n")

    def test_the_pull_request_is_read_once_with_the_jobs_token(self):
        self.settle({PULL_PATH: pull_request(), REVIEWS_PATH: NO_REVIEWS})
        self.assertEqual(self.stub.paths(), [PULL_PATH, REVIEWS_PATH])
        for _, _, headers in self.stub.requests:
            self.assertEqual(headers.get("Authorization"), f"Bearer {TOKEN}")
        _, _, headers = self.stub.requests[0]
        self.assertEqual(headers.get("Accept"), "application/vnd.github+json")
        self.assertEqual(headers.get("X-GitHub-Api-Version"), "2022-11-28")


class GivenThePullRequestChangedDuringTheWait(SettleTest):
    def assert_skipped(self, result, reason):
        self.assertEqual(self.decision(result), {"decision": "skip", "reason": reason})
        # A skip after the wait is an expected outcome, not an error: the run stays green and quiet.
        self.assertEqual(result.errors(), [])
        self.assertEqual(result.summary, f"Claude review: skipped ({reason})\n")

    def test_a_newer_push_skips_as_superseded(self):
        self.assert_skipped(self.settle({PULL_PATH: pull_request(head=NEWER)}), "superseded")

    def test_a_pull_request_made_a_draft_skips_as_draft(self):
        self.assert_skipped(self.settle({PULL_PATH: pull_request(draft=True)}), "draft")

    def test_a_closed_pull_request_skips_as_closed(self):
        self.assert_skipped(self.settle({PULL_PATH: pull_request(state="closed")}), "closed")

    def test_closed_is_named_before_draft_and_draft_before_superseded(self):
        self.assert_skipped(self.settle({PULL_PATH: pull_request(state="closed", draft=True, head=NEWER)}), "closed")
        self.assert_skipped(self.settle({PULL_PATH: pull_request(draft=True, head=NEWER)}), "draft")


class GivenNoClearAnswerFromGitHub(SettleTest):
    def test_an_error_status_fails_the_check(self):
        for status in (401, 403, 404, 422, 500, 502):
            with self.subTest(status=status):
                result = self.settle({PULL_PATH: (status, json.dumps({"message": "nope"}))})
                self.assert_failed(result, f"GitHub answered HTTP {status}")

    def test_a_redirect_is_not_followed_and_fails_the_check(self):
        for status in (301, 302, 307, 308):
            with self.subTest(status=status):
                # The redirect points at a second server that would answer an unchanged pull request.
                with StubServer({"/elsewhere": pull_request()}) as elsewhere:
                    result = self.settle({PULL_PATH: (status, "", {"Location": f"{elsewhere.url}/elsewhere"})})
                self.assert_failed(result, f"GitHub answered HTTP {status}")
                self.assertEqual(elsewhere.requests, [], "the redirect was followed")

    def test_a_body_that_is_not_json_fails_the_check(self):
        self.assert_failed(self.settle({PULL_PATH: (200, "<html>not json</html>")}), "was not JSON")

    def test_a_body_that_is_not_a_pull_request_fails_the_check(self):
        bodies: list[object] = [
            [],
            "open",
            {},
            {"state": "open", "draft": False},
            {"state": "open", "draft": False, "head": HEAD},
            {"state": "open", "draft": False, "head": {}},
            {"state": "open", "draft": False, "head": {"sha": 7}},
            {"state": "open", "draft": "false", "head": {"sha": HEAD}},
            {"state": None, "draft": False, "head": {"sha": HEAD}},
            {"draft": False, "head": {"sha": HEAD}},
        ]
        for body in bodies:
            with self.subTest(body=body):
                self.assert_failed(self.settle({PULL_PATH: (200, json.dumps(body))}), "was not a pull request")

    def test_an_answer_larger_than_a_pull_request_fails_the_check(self):
        body = json.dumps({"state": "open", "draft": False, "head": {"sha": HEAD}, "padding": "x" * 1_100_000})
        self.assert_failed(self.settle({PULL_PATH: (200, body)}), "was larger than this check reads")

    def test_an_answer_that_never_ends_is_cut_off_after_the_total_time(self):
        started = time.monotonic()
        result = self.settle({PULL_PATH: StubServer.DRIP}, substitutions={"TOTAL_SECONDS = 30": "TOTAL_SECONDS = 0.5"})
        self.assert_failed(result, "Could not reach GitHub to read pull request #42 (TotalTimeout)")
        self.assertLess(time.monotonic() - started, 5, "the check ran on past its total time")

    def test_no_answer_in_time_fails_the_check(self):
        result = self.settle(
            {PULL_PATH: StubServer.HANG}, substitutions={"TIMEOUT_SECONDS = 10": "TIMEOUT_SECONDS = 0.5"}
        )
        self.assert_failed(result, "Could not reach GitHub to read pull request #42")

    def test_a_connection_closed_without_an_answer_fails_the_check(self):
        self.assert_failed(self.settle({PULL_PATH: StubServer.DROP}), "Could not reach GitHub to read pull request #42")

    def test_a_refused_connection_fails_the_check(self):
        self.assert_failed(self.settle(api_url=closed_port_url()), "Could not reach GitHub to read pull request #42")

    def test_an_empty_or_missing_token_fails_the_check_without_asking_github(self):
        for token in ("", None):
            with self.subTest(token=token):
                self.assert_failed(self.settle(GITHUB_TOKEN=token), "no token")
                self.assertEqual(self.stub.paths(), [])


class GivenTheSettleWait(SettleTest):
    # A minute lasts a tenth of a second in these tests.
    FAST: ClassVar[dict[str, str]] = {"SECONDS_PER_MINUTE = 60": "SECONDS_PER_MINUTE = 0.1"}

    def test_a_wait_of_zero_checks_at_once(self):
        started = time.monotonic()
        result = self.settle({PULL_PATH: pull_request()}, SETTLE_MINUTES="0")
        self.assertEqual(self.decision(result), PUSH)
        self.assertLess(time.monotonic() - started, 3)

    def test_the_check_comes_after_the_wait(self):
        started = time.monotonic()
        result = self.settle({PULL_PATH: pull_request()}, substitutions=self.FAST, SETTLE_MINUTES="5")
        self.assertEqual(self.decision(result), PUSH)
        self.assertGreaterEqual(time.monotonic() - started, 0.5)

    def test_the_longest_wait_is_thirty_minutes(self):
        # Only that 30 is accepted matters here, so the wait itself is nothing.
        no_wait = {"SECONDS_PER_MINUTE = 60": "SECONDS_PER_MINUTE = 0"}
        result = self.settle({PULL_PATH: pull_request()}, substitutions=no_wait, SETTLE_MINUTES="30")
        self.assertEqual(self.decision(result), PUSH)

    def test_a_wait_that_is_not_a_whole_number_of_minutes_up_to_thirty_fails_without_asking_github(self):
        for minutes in ("", "-1", "31", "2.5", "five", "1e3", " 5", "\uff15", None):
            with self.subTest(minutes=minutes):
                result = self.settle({PULL_PATH: pull_request()}, substitutions=self.FAST, SETTLE_MINUTES=minutes)
                self.assert_failed(result, "settle-minutes")
                self.assertEqual(self.stub.paths(), [])


class GivenADecisionThatCannotBeChecked(SettleTest):
    def test_a_decision_without_a_commit_after_the_push_fails_without_asking_github(self):
        for head_sha in (None, "", "abc", HEAD.upper(), HEAD + "0", 7):
            with self.subTest(head_sha=head_sha):
                result = self.settle(DECISION=compact({**PUSH, "head_sha": head_sha}))
                self.assert_failed(result, "names no commit after the push")
                self.assertEqual(self.stub.paths(), [])

    def test_a_decision_without_a_pull_request_number_fails_without_asking_github(self):
        for pull in (None, {}, {"number": "42"}, {"number": 0}, {"number": True}, {"number": "42/../../x"}):
            with self.subTest(pull_request=pull):
                result = self.settle(DECISION=compact({**PUSH, "pull_request": pull}))
                self.assert_failed(result, "names no pull request")
                self.assertEqual(self.stub.paths(), [])

    def test_a_decision_that_is_not_a_push_fire_fails_without_asking_github(self):
        for value in ("", "not json", "[]", compact({**PUSH, "kind": "opened"}), compact({"decision": "skip"})):
            with self.subTest(value=value):
                self.assert_failed(self.settle(DECISION=value), "is not a Push request")
                self.assertEqual(self.stub.paths(), [])

    def test_a_repository_name_that_is_not_valid_fails_without_asking_github(self):
        for repository in ("", "cipherstash", "cipherstash/example/x", "../example", "cipher stash/example"):
            with self.subTest(repository=repository):
                with StubServer({PULL_PATH: pull_request()}) as stub:
                    result = run_step(
                        "settle", "check", inputs(), api_url=stub.url, runner={"GITHUB_REPOSITORY": repository}
                    )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_failed(result, "repository")
                self.assertEqual(stub.paths(), [])


# The unchanged-push check. After the settle wait, a push that still leaves the pull request adding and removing the
# same lines, at the same places, as at the commit the review agent's last review attestation names, is skipped.
REVIEWED = "0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a"
OTHER = "0b0b0b0b0b0b0b0b0b0b0b0b0b0b0b0b0b0b0b0b"


def unchanged_skip(reviewed=BEFORE):
    """The diff-unchanged skip, which names the reviewed commit it compared with."""
    return {"decision": "skip", "reason": "diff-unchanged", "reviewed_sha": reviewed}


def compare_path(base, head):
    return f"/repos/cipherstash/example/compare/{base}...{head}"


# When the review agent posted its review attestation.
REVIEWED_AT = "2026-03-02T10:00:00Z"


def review(commit, body, login="cipherstash-agent", submitted_at=REVIEWED_AT):
    return {
        "user": {"login": login},
        "commit_id": commit,
        "body": body,
        "state": "COMMENTED",
        "submitted_at": submitted_at,
    }


def attestation(commit, login="cipherstash-agent", named=None, submitted_at=REVIEWED_AT):
    """A review attestation, as the review agent posts one: it names the reviewed commit by its short id."""
    short = (named or commit)[:7]
    body = (
        f"## Review attestation\n\nReviewed `{short}` · posted from Claude Code · `claude-opus-5` · effort medium\n\n"
        "**Findings (0):** none."
    )
    return review(commit, body, login, submitted_at)


def reviews(*items):
    return (200, json.dumps(list(items)))


def events_path(page):
    """A page of the pull request's events, which say when its base branch was changed."""
    return f"/repos/cipherstash/example/issues/42/events?per_page=100&page={page}"


EVENTS_PATH = events_path(1)


def event(kind, created_at):
    return {"event": kind, "created_at": created_at, "actor": {"login": "octocat"}, "commit_id": None}


def events(*items):
    return (200, json.dumps(list(items)))


# The pull request's base branch changed (it was retargeted, with GitHub's Edit button) before and after the review.
RETARGETED_BEFORE = event("base_ref_changed", "2026-03-01T09:00:00Z")
RETARGETED_AFTER = event("base_ref_changed", "2026-03-02T11:00:00Z")


def commit_path(commit):
    """GitHub's answer for a commit, which says when it was made."""
    return f"/repos/cipherstash/example/commits/{commit}"


# When the reviewed commit was made: before its review started, and so before the attestation was posted.
COMMITTED_AT = "2026-03-02T09:30:00Z"


def commit(sha, committed_at=COMMITTED_AT):
    return (200, json.dumps({"sha": sha, "commit": {"committer": {"name": "Octo Cat", "date": committed_at}}}))


def ancestry_path(attested):
    """GitHub's comparison of the commit before the push with the attested commit. Asked this way round, an ancestor
    gives "behind" and a comparison that lists no files."""
    return compare_path(BEFORE, attested)


def ancestry(status, ahead_by=0):
    """GitHub's comparison of the commit before the push with the attested commit: "behind" means the attested commit
    is an ancestor of the commit before the push."""
    return (200, json.dumps({"status": status, "ahead_by": ahead_by, "behind_by": 1, "files": []}))


def changed_file(patch, filename="src/keys.py", status="modified", sha="5" * 40):
    return {"filename": filename, "status": status, "sha": sha, "changes": 2, "patch": patch}


# The base branch's commit the pull request started from, and the newer one a rebase or a merge of the base branch
# moved it to: the merge bases of GitHub's comparisons of the base branch with the reviewed commit and with the commit
# after the push.
BASE = "0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c"
NEWER_BASE = "0d0d0d0d0d0d0d0d0d0d0d0d0d0d0d0d0d0d0d0d"


def changes(*files, merge_base=BASE, status="ahead"):
    """GitHub's comparison of the base branch with a commit: the pull request's changes at that commit, from the merge
    base. Also GitHub's comparison of one base branch commit with a newer one, which is what the base branch changed."""
    return (
        200,
        json.dumps(
            {
                "status": status,
                "ahead_by": 1,
                "behind_by": 0,
                "merge_base_commit": {"sha": merge_base},
                "files": list(files),
            }
        ),
    )


# The pull request's one edit, as the review agent reviewed it: a check added in rotate().
EDIT = "@@ -10,6 +10,7 @@ def rotate():\n     key = load()\n     audit(key)\n+    check(key)\n     return key\n"
# The same edit after a clean rebase: the base branch added lines above it, so only the line numbers moved.
EDIT_MOVED_DOWN = EDIT.replace("@@ -10,6 +10,7 @@", "@@ -14,6 +14,7 @@")
# A different edit at the same place.
EDIT_CHANGED = EDIT.replace("+    check(key)", "+    check(key, strict=True)")
# The same added line, in another function of the same file.
EDIT_IN_ANOTHER_FUNCTION = (
    "@@ -30,6 +30,7 @@ def revoke():\n     key = find()\n     forget(key)\n+    check(key)\n     return key\n"
)
# The same edit moved into a second copy of the same block further down rotate(): the same lines around it and the
# same function, so only its line numbers tell it from EDIT.
EDIT_IN_AN_IDENTICAL_BLOCK = EDIT.replace("@@ -10,6 +10,7 @@", "@@ -30,6 +30,7 @@")
# What the base branch changed from BASE to NEWER_BASE: 4 lines added near the top of the pull request's file, above its
# edit, so a clean rebase moves the edit down by 4.
BASE_ADDS_FOUR_LINES_ABOVE = changed_file(
    "@@ -1,3 +1,7 @@\n import os\n+import sys\n+import json\n+import time\n+import re\n \n \n"
)
# What the base branch changed in another file.
BASE_CHANGES_ANOTHER_FILE = changed_file("@@ -1,3 +1,4 @@\n a\n+b\n c\n d\n", "src/other.py")


def routes(
    *extra,
    attested=BEFORE,
    at_attested=EDIT,
    at_head=EDIT_MOVED_DOWN,
    head_base=NEWER_BASE,
    base_changes=(BASE_ADDS_FOUR_LINES_ABOVE,),
):
    """The answers for a push whose last review attestation names attested: the pull request, its reviews, its changes
    at attested (from BASE) and at the commit after the push (from head_base), and what the base branch changed from
    BASE to head_base. By default, a clean rebase onto a base branch that added 4 lines above the edit."""
    table = {
        PULL_PATH: pull_request(),
        REVIEWS_PATH: reviews(attestation(attested)),
        commit_path(attested): commit(attested),
        EVENTS_PATH: events(event("labeled", "2026-03-02T11:00:00Z")),
        compare_path("main", attested): changes(changed_file(at_attested)),
        compare_path("main", HEAD): changes(changed_file(at_head), merge_base=head_base),
    }
    if head_base != BASE:
        table[compare_path(BASE, head_base)] = changes(*base_changes)
    for path, answer in extra:
        table[path] = answer
    return table


class UnchangedPushTest(SettleTest):
    def assert_unchanged(self, result, reviewed=BEFORE):
        self.assertEqual(self.decision(result), unchanged_skip(reviewed))
        # An unchanged push is an expected outcome: the run stays green and quiet.
        self.assertEqual(result.errors(), [])
        self.assertEqual(result.warnings(), [])
        self.assertEqual(result.summary, "Claude review: skipped (diff-unchanged)\n")

    def assert_sent(self, result, warning=None):
        self.assertEqual(self.decision(result), PUSH)
        self.assertEqual(result.errors(), [])
        if warning is None:
            self.assertEqual(result.warnings(), [])
        else:
            self.assertEqual(len(result.warnings()), 1, result.stdout)
            self.assertIn(warning, result.warnings()[0])
            self.assertIn("the review is requested", result.warnings()[0])
        self.assertEqual(result.summary, "Claude review: requested (push, by @octocat, pull request #42)\n")


class GivenAPushThatChangesNothing(UnchangedPushTest):
    def test_a_clean_rebase_is_skipped(self):
        # The last review covered the commit before the push; the rebase only moved the edit's line numbers.
        self.assert_unchanged(self.settle(routes()))

    def test_a_clean_merge_of_the_base_branch_is_skipped(self):
        # The base branch changed another file; the pull request's own changes are the same.
        merged = routes(at_head=EDIT, base_changes=(BASE_CHANGES_ANOTHER_FILE,))
        self.assert_unchanged(self.settle(merged))

    def test_a_base_branch_change_below_the_edit_leaves_it_where_it_was(self):
        below = changed_file("@@ -40,3 +40,4 @@ def revoke():\n a\n+b\n c\n d\n")
        self.assert_unchanged(self.settle(routes(at_head=EDIT, base_changes=(below,))))

    def test_base_branch_changes_above_the_edit_move_it_by_their_net_lines(self):
        # Two changes above the edit: 4 lines added, then 3 lines replaced by 2, so the edit moves down by 3.
        above = changed_file(
            "@@ -1,3 +1,7 @@\n import os\n+import sys\n+import json\n+import time\n+import re\n \n \n"
            "@@ -4,6 +8,5 @@ def load():\n a\n b\n-c\n-d\n-e\n+f\n+g\n h\n"
        )
        table = routes(at_head=EDIT.replace("@@ -10,6 +10,7 @@", "@@ -13,6 +13,7 @@"), base_changes=(above,))
        self.assert_unchanged(self.settle(table))

    def test_an_empty_commit_is_skipped(self):
        self.assert_unchanged(self.settle(routes(at_head=EDIT, head_base=BASE)))

    def test_a_push_matching_an_earlier_reviewed_commit_is_skipped(self):
        # The attestation names an ancestor of the commit before the push, and the pull request's changes are those
        # it reviewed: say a push that changed a line and the push that changed it back.
        table = routes((ancestry_path(REVIEWED), ancestry("behind")), attested=REVIEWED)
        self.assert_unchanged(self.settle(table), REVIEWED)
        # Asked with the commit before the push first, so the answer lists no files however far apart they are.
        self.assertIn(ancestry_path(REVIEWED), self.stub.paths())
        self.assertNotIn(compare_path(REVIEWED, BEFORE), self.stub.paths())

    def test_the_last_attestation_counts_even_after_later_reviews_without_one(self):
        table = routes()
        table[REVIEWS_PATH] = reviews(attestation(OTHER), attestation(BEFORE), review(BEFORE, ""))
        self.assert_unchanged(self.settle(table))

    def test_the_review_agents_login_is_matched_ignoring_case(self):
        table = routes()
        table[REVIEWS_PATH] = reviews(attestation(BEFORE, login="CipherStash-Agent"))
        self.assert_unchanged(self.settle(table))

    def test_the_pull_requests_changes_are_read_against_its_base_branch(self):
        self.settle(routes())
        self.assertEqual(
            self.stub.paths(),
            [
                PULL_PATH,
                REVIEWS_PATH,
                commit_path(BEFORE),
                EVENTS_PATH,
                compare_path("main", BEFORE),
                compare_path("main", HEAD),
                compare_path(BASE, NEWER_BASE),
            ],
        )

    def test_a_base_branch_changed_before_the_review_is_skipped(self):
        # The review saw the pull request's changes against the base branch it has now.
        table = routes()
        table[EVENTS_PATH] = events(RETARGETED_BEFORE, event("labeled", "2026-03-02T11:00:00Z"))
        self.assert_unchanged(self.settle(table))

    def test_the_skip_names_the_reviewed_commit_it_compared_with(self):
        # So the self-test checks the commit the settle job compared with, not a later attestation's.
        table = routes((ancestry_path(REVIEWED), ancestry("behind")), attested=REVIEWED)
        decision = self.decision(self.settle(table))
        self.assertEqual(decision, {"decision": "skip", "reason": "diff-unchanged", "reviewed_sha": REVIEWED})

    def test_what_the_base_branch_changed_is_not_read_when_the_merge_base_is_the_same(self):
        self.settle(routes(at_head=EDIT, head_base=BASE))
        self.assertNotIn(compare_path(BASE, NEWER_BASE), self.stub.paths())


class GivenAPushThatChangesSomething(UnchangedPushTest):
    def test_a_code_change_is_sent(self):
        self.assert_sent(self.settle(routes(at_head=EDIT_CHANGED)))

    def test_a_rebase_that_also_changes_code_is_sent(self):
        self.assert_sent(self.settle(routes(at_head=EDIT_CHANGED.replace("-10,6 +10,7", "-14,6 +14,7"))))

    def test_the_same_edit_moved_to_another_function_is_sent(self):
        self.assert_sent(self.settle(routes(at_head=EDIT_IN_ANOTHER_FUNCTION)))

    def test_the_same_edit_moved_to_an_identical_block_is_sent(self):
        # The same lines around it and the same function, but 20 lines further down, with the base branch the same.
        self.assert_sent(self.settle(routes(at_head=EDIT_IN_AN_IDENTICAL_BLOCK, head_base=BASE)))

    def test_the_same_edit_moved_further_than_the_base_branch_moved_it_is_sent(self):
        # The base branch added 4 lines above the edit, but the edit moved down by 24: into an identical block.
        moved = EDIT.replace("@@ -10,6 +10,7 @@", "@@ -34,6 +34,7 @@")
        self.assert_sent(self.settle(routes(at_head=moved)))

    def test_the_same_edit_moved_by_a_base_branch_change_in_another_file_is_sent(self):
        self.assert_sent(self.settle(routes(base_changes=(BASE_CHANGES_ANOTHER_FILE,))))

    def test_the_same_edit_not_moved_when_the_base_branch_added_lines_above_it_is_sent(self):
        self.assert_sent(self.settle(routes(at_head=EDIT)))

    def test_a_base_branch_changed_after_the_review_is_sent(self):
        # Retargeting the pull request requests no review, so the changes against the new base branch were never
        # reviewed, even when the push after it, here an empty commit, changes nothing against that branch.
        for when in (RETARGETED_AFTER["created_at"], REVIEWED_AT):
            with self.subTest(changed_at=when):
                table = routes(at_head=EDIT, head_base=BASE)
                table[EVENTS_PATH] = events(RETARGETED_BEFORE, event("base_ref_changed", when))
                self.assert_sent(self.settle(table))
                self.assertNotIn(compare_path("main", HEAD), self.stub.paths())

    def test_a_base_branch_changed_while_the_review_ran_is_sent(self):
        # The review read the pull request's changes when it started, after its commit was made, and posted its
        # attestation at the end. A change of base branch between the two was not in what it read.
        table = routes(at_head=EDIT, head_base=BASE)
        table[EVENTS_PATH] = events(RETARGETED_BEFORE, event("base_ref_changed", "2026-03-02T09:55:00Z"))
        self.assert_sent(self.settle(table))
        self.assertNotIn(compare_path("main", HEAD), self.stub.paths())

    def test_a_commit_time_later_than_the_attestation_is_not_used(self):
        # A commit's time is set by whoever made it, so the attestation's time is the latest the review started.
        table = routes(at_head=EDIT, head_base=BASE)
        table[commit_path(BEFORE)] = commit(BEFORE, committed_at="2026-03-03T00:00:00Z")
        table[EVENTS_PATH] = events(RETARGETED_AFTER)
        self.assert_sent(self.settle(table))

    def test_a_base_branch_changed_after_the_review_on_a_later_page_of_events_is_sent(self):
        table = routes(at_head=EDIT, head_base=BASE)
        table[EVENTS_PATH] = events(*[event("labeled", "2026-03-01T09:00:00Z") for _ in range(100)])
        table[events_path(2)] = events(RETARGETED_AFTER)
        self.assert_sent(self.settle(table))

    def test_a_new_file_is_sent(self):
        table = routes()
        table[compare_path("main", HEAD)] = changes(
            changed_file(EDIT_MOVED_DOWN), changed_file("@@ -0,0 +1 @@\n+x = 1\n", "src/new.py", "added")
        )
        self.assert_sent(self.settle(table))

    def test_a_rename_with_no_content_change_is_sent(self):
        table = routes()
        renamed = {**changed_file(EDIT_MOVED_DOWN), "filename": "src/rotation.py", "status": "renamed"}
        table[compare_path("main", HEAD)] = changes({**renamed, "previous_filename": "src/keys.py"})
        self.assert_sent(self.settle(table))

    def test_a_changed_binary_file_is_sent(self):
        # GitHub gives no patch for a binary file, only its contents' id.
        binary = {"filename": "logo.png", "status": "modified", "changes": 0}
        table = routes()
        table[compare_path("main", BEFORE)] = changes({**binary, "sha": "6" * 40})
        table[compare_path("main", HEAD)] = changes({**binary, "sha": "7" * 40})
        self.assert_sent(self.settle(table))

    def test_an_unchanged_binary_file_is_skipped(self):
        binary = {"filename": "logo.png", "status": "modified", "changes": 0, "sha": "6" * 40}
        table = routes()
        table[compare_path("main", BEFORE)] = changes(binary)
        table[compare_path("main", HEAD)] = changes(binary)
        self.assert_unchanged(self.settle(table))

    def test_a_code_push_superseded_by_a_clean_rebase_is_sent(self):
        # The review covered REVIEWED. A code push from REVIEWED to BEFORE was superseded during its settle wait, and
        # this push rebased BEFORE cleanly. Against BEFORE nothing changed; against the reviewed commit the code did.
        table = routes(
            (ancestry_path(REVIEWED), ancestry("behind")),
            (compare_path("main", BEFORE), changes(changed_file(EDIT_CHANGED))),
            attested=REVIEWED,
            at_head=EDIT_CHANGED.replace("-10,6 +10,7", "-14,6 +14,7"),
        )
        self.assert_sent(self.settle(table))
        self.assertNotIn(compare_path("main", BEFORE), self.stub.paths())


class GivenNoVerifiedReviewBaseline(UnchangedPushTest):
    def assert_sent_without_comparing(self, result):
        self.assert_sent(result)
        self.assertFalse(
            [path for path in self.stub.paths() if path.startswith(compare_path("main", ""))],
            "the pull request's changes were compared without a verified baseline",
        )

    def test_no_attestation_is_sent(self):
        table = routes()
        table[REVIEWS_PATH] = NO_REVIEWS
        self.assert_sent_without_comparing(self.settle(table))

    def test_an_unreviewed_code_push_superseded_by_an_empty_commit_is_sent(self):
        # The commit before the push had no review, so matching it proves nothing.
        table = routes(at_head=EDIT)
        table[REVIEWS_PATH] = reviews(review(BEFORE, "Looks fine to me"), review(BEFORE, ""))
        self.assert_sent_without_comparing(self.settle(table))

    def test_an_attestation_by_another_account_is_ignored(self):
        table = routes(at_head=EDIT)
        table[REVIEWS_PATH] = reviews(attestation(BEFORE, login="mallory"))
        self.assert_sent_without_comparing(self.settle(table))

    def test_an_attestation_naming_a_commit_that_is_not_an_ancestor_is_sent(self):
        for status in ("ahead", "diverged"):
            with self.subTest(status=status):
                table = routes((ancestry_path(REVIEWED), ancestry(status, ahead_by=2)), attested=REVIEWED)
                self.assert_sent_without_comparing(self.settle(table))

    def test_an_attestation_naming_the_commit_after_the_push_is_sent(self):
        table = routes((ancestry_path(HEAD), ancestry("ahead", ahead_by=1)), attested=HEAD)
        self.assert_sent_without_comparing(self.settle(table))

    def test_an_attestation_whose_review_is_on_another_commit_is_sent(self):
        # The text names one commit and the review was posted on another, so which one was reviewed is not clear.
        table = routes()
        table[REVIEWS_PATH] = reviews(attestation(BEFORE, named=OTHER))
        self.assert_sent_without_comparing(self.settle(table))

    def test_a_decision_without_a_commit_before_the_push_is_sent_without_reading_reviews(self):
        for before in (None, "abc", "ABCDEF" + BEFORE[6:]):
            with self.subTest(before_sha=before):
                result = self.settle(routes(), DECISION=compact({**PUSH, "before_sha": before}))
                self.assertEqual(self.decision(result), json.loads(compact({**PUSH, "before_sha": before})))
                self.assertEqual(result.warnings(), [])
                self.assertEqual(self.stub.paths(), [PULL_PATH])

    def test_a_skip_after_the_wait_is_made_before_any_review_is_read(self):
        for pull in (pull_request(state="closed"), pull_request(draft=True), pull_request(head=NEWER)):
            with self.subTest(pull=pull):
                table = routes()
                table[PULL_PATH] = pull
                self.settle(table)
                self.assertEqual(self.stub.paths(), [PULL_PATH])


class GivenTheComparisonCannotBeMade(UnchangedPushTest):
    """Anything but a clear and complete answer sends the review, with a warning: an extra review costs less than a
    missed one."""

    def test_the_reviews_cannot_be_read(self):
        for answer in ((500, "{}"), (404, "{}"), (200, "not json"), (200, "{}"), (200, "[7]"), StubServer.DROP):
            with self.subTest(answer=answer):
                table = routes()
                table[REVIEWS_PATH] = answer
                self.assert_sent(self.settle(table), "the pull request's reviews")

    def test_more_reviews_than_the_check_reads(self):
        table = routes()
        page = [review(BEFORE, "") for _ in range(100)]
        for number in range(1, 6):
            table[reviews_path(number)] = reviews(*page)
        self.assert_sent(self.settle(table), "more reviews than the 500")
        self.assertNotIn(reviews_path(6), self.stub.paths())

    def test_reviews_on_a_second_page_are_read(self):
        table = routes()
        table[REVIEWS_PATH] = reviews(*[review(OTHER, "") for _ in range(100)])
        table[reviews_path(2)] = reviews(attestation(BEFORE))
        self.assert_unchanged(self.settle(table))

    def test_the_events_cannot_be_read(self):
        bad = (
            (500, "{}"),
            (403, "{}"),
            (200, "not json"),
            (200, "{}"),
            (200, "[7]"),
            events({"event": "base_ref_changed"}),
            events(event("base_ref_changed", "yesterday")),
            StubServer.DROP,
        )
        for answer in bad:
            with self.subTest(answer=answer):
                table = routes()
                table[EVENTS_PATH] = answer
                self.assert_sent(self.settle(table), "the pull request's events")

    def test_the_reviewed_commit_cannot_be_read(self):
        bad = (
            (404, "{}"),
            (200, "not json"),
            (200, "[]"),
            (200, json.dumps({"sha": BEFORE, "commit": {}})),
            commit(BEFORE, committed_at="yesterday"),
            StubServer.DROP,
        )
        for answer in bad:
            with self.subTest(answer=answer):
                table = routes()
                table[commit_path(BEFORE)] = answer
                self.assert_sent(self.settle(table), f"commit {BEFORE}")
                self.assertNotIn(EVENTS_PATH, self.stub.paths())

    def test_more_events_than_the_check_reads(self):
        table = routes()
        page = [event("labeled", "2026-03-01T09:00:00Z") for _ in range(100)]
        for number in range(1, 6):
            table[events_path(number)] = events(*page)
        self.assert_sent(self.settle(table), "more events than the 500")
        self.assertNotIn(events_path(6), self.stub.paths())

    def test_an_attestation_without_a_time(self):
        for submitted_at in (None, "", "soon"):
            with self.subTest(submitted_at=submitted_at):
                table = routes()
                table[REVIEWS_PATH] = reviews(attestation(BEFORE, submitted_at=submitted_at))
                self.assert_sent(self.settle(table), "when the review agent posted")

    def test_the_ancestry_cannot_be_read(self):
        for answer in ((404, "{}"), (500, "{}"), (200, "not json"), (200, "{}"), StubServer.DROP):
            with self.subTest(answer=answer):
                table = routes((ancestry_path(REVIEWED), answer), attested=REVIEWED)
                self.assert_sent(self.settle(table), "comparison")

    def test_the_pull_requests_changes_cannot_be_read(self):
        failures = (
            (500, "{}"),
            (404, "{}"),
            (200, "not json"),
            (200, "[]"),
            (200, json.dumps({"status": "ahead"})),
            (200, json.dumps({"files": "none"})),
            (200, json.dumps({"files": [7]})),
            (200, json.dumps({"files": [{"status": "modified", "patch": EDIT}]})),
            StubServer.DROP,
        )
        for path in (compare_path("main", BEFORE), compare_path("main", HEAD)):
            for answer in failures:
                with self.subTest(path=path, answer=answer):
                    table = routes()
                    table[path] = answer
                    self.assert_sent(self.settle(table), "comparison")

    def test_what_the_base_branch_changed_cannot_be_read(self):
        failures = (
            (500, "{}"),
            (404, "{}"),
            (200, "not json"),
            (200, json.dumps({"status": "ahead"})),
            (200, json.dumps({"status": "ahead", "files": [7]})),
            StubServer.DROP,
        )
        for answer in failures:
            with self.subTest(answer=answer):
                self.assert_sent(self.settle(routes((compare_path(BASE, NEWER_BASE), answer))), "comparison")

    def test_a_base_branch_that_did_not_move_forward(self):
        # The merge base after the push is not a descendant of the one before, as when the base branch was rewritten:
        # what lies between them is not what moved the edit.
        for status in ("behind", "diverged"):
            with self.subTest(status=status):
                answer = changes(BASE_ADDS_FOUR_LINES_ABOVE, status=status)
                self.assert_sent(self.settle(routes((compare_path(BASE, NEWER_BASE), answer))), "base branch")

    def test_a_base_branch_change_overlapping_the_edit(self):
        # The base branch removed a line the edit's hunk spans, so where the edit went cannot be told.
        overlapping = changed_file("@@ -9,4 +9,3 @@ def rotate():\n a\n-b\n c\n d\n")
        table = routes(at_head=EDIT.replace("@@ -10,6 +10,7 @@", "@@ -9,6 +9,7 @@"), base_changes=(overlapping,))
        self.assert_sent(self.settle(table), "base branch")

    def test_a_base_branch_change_to_the_file_with_no_patch(self):
        no_patch = {"filename": "src/keys.py", "status": "modified", "sha": "8" * 40, "changes": 900}
        self.assert_sent(self.settle(routes(base_changes=(no_patch,))), "base branch")

    def test_a_base_branch_change_to_a_file_the_pull_request_has_no_patch_for(self):
        # The pull request changes logo.png, and GitHub gives no patch for it, only its contents' id. The base branch
        # also changed logo.png, and the push kept the pull request's version, so its id is the same: the pull request
        # now undoes the base branch's change, which no review saw. With or without a patch for the base branch's
        # change, and under the name the file had before the pull request renamed it, the push is sent.
        binary = {"filename": "logo.png", "status": "modified", "changes": 0, "sha": "6" * 40}
        renamed = {**binary, "filename": "brand.png", "status": "renamed", "previous_filename": "logo.png"}
        base_patch = changed_file("@@ -1 +1 @@\n-a\n+b\n", "logo.png")
        base_no_patch = {"filename": "logo.png", "status": "modified", "changes": 0, "sha": "9" * 40}
        for pulled, base in ((binary, base_no_patch), (binary, base_patch), (renamed, base_no_patch)):
            with self.subTest(pulled=pulled["filename"], base_patch="patch" in base):
                table = routes(base_changes=(BASE_ADDS_FOUR_LINES_ABOVE, base))
                table[compare_path("main", BEFORE)] = changes(changed_file(EDIT), pulled)
                at_head = changes(changed_file(EDIT_MOVED_DOWN), pulled, merge_base=NEWER_BASE)
                table[compare_path("main", HEAD)] = at_head
                self.assert_sent(self.settle(table), "base branch")

    def test_a_base_branch_change_to_another_file_leaves_a_file_with_no_patch_unchanged(self):
        binary = {"filename": "logo.png", "status": "modified", "changes": 0, "sha": "6" * 40}
        table = routes(base_changes=(BASE_ADDS_FOUR_LINES_ABOVE, BASE_CHANGES_ANOTHER_FILE))
        table[compare_path("main", BEFORE)] = changes(changed_file(EDIT), binary)
        table[compare_path("main", HEAD)] = changes(changed_file(EDIT_MOVED_DOWN), binary, merge_base=NEWER_BASE)
        self.assert_unchanged(self.settle(table))

    def test_a_base_branch_change_that_lists_too_many_files(self):
        many = [changed_file("@@ -1 +1 @@\n-a\n+b\n", f"src/file{number}.py") for number in range(300)]
        self.assert_sent(self.settle(routes(base_changes=many)), "300")

    def test_a_comparison_without_a_merge_base(self):
        table = routes()
        table[compare_path("main", HEAD)] = (200, json.dumps({"status": "ahead", "files": [changed_file(EDIT)]}))
        self.assert_sent(self.settle(table), "merge base")

    def test_a_truncated_comparison(self):
        # GitHub lists at most 300 files in a comparison, so a list that long may be cut off.
        many = [changed_file(EDIT, f"src/file{number}.py") for number in range(300)]
        table = routes()
        table[compare_path("main", BEFORE)] = changes(*many)
        table[compare_path("main", HEAD)] = changes(*many)
        self.assert_sent(self.settle(table), "300")

    def test_a_file_with_neither_a_patch_nor_a_contents_id(self):
        table = routes()
        table[compare_path("main", HEAD)] = changes({"filename": "src/keys.py", "status": "modified", "changes": 2})
        table[compare_path("main", BEFORE)] = changes({"filename": "src/keys.py", "status": "modified", "changes": 2})
        self.assert_sent(self.settle(table), "comparison")

    def test_a_patch_whose_hunk_header_cannot_be_read(self):
        table = routes(at_attested="@@ broken @@\n+x\n", at_head="@@ broken @@\n+x\n")
        self.assert_sent(self.settle(table), "comparison")

    def test_a_pull_request_without_a_base_branch(self):
        table = routes()
        table[PULL_PATH] = (200, json.dumps({"state": "open", "draft": False, "head": {"sha": HEAD}}))
        self.assert_sent(self.settle(table), "base branch")

    def test_no_review_agent(self):
        for agent in ("", None, "not a login!"):
            with self.subTest(agent=agent):
                self.assert_sent(self.settle(routes(), REVIEW_AGENT=agent), "review agent")

    def test_an_answer_that_never_ends(self):
        table = routes()
        table[compare_path("main", HEAD)] = StubServer.DRIP
        result = self.settle(table, substitutions={"TOTAL_SECONDS = 30": "TOTAL_SECONDS = 0.5"})
        self.assert_sent(result, "TotalTimeout")


class GivenTheStepAsTheWorkflowWritesIt(unittest.TestCase):
    """The step as the workflow writes it, run by bash: it runs the checked-out file, or, without it, still leaves the
    settle-check-failed skip, an error and the summary line, as the file does when it cannot check."""

    def run_as_written(self, step_file, outcome="success"):
        with StubServer({PULL_PATH: pull_request()}) as stub:
            env = inputs(STEP_FILE=str(step_file), CHECKOUT_OUTCOME=outcome)
            result = run_step_as_written("settle", "check", env, api_url=stub.url)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def assert_failed(self, result):
        self.assertEqual(json.loads(result.outputs["decision"]), {"decision": "skip", "reason": "settle-check-failed"})
        self.assertIn("no review was requested", result.errors()[-1])
        self.assertTrue(result.summary.endswith("Claude review: skipped (settle-check-failed)\n"), result.summary)

    def test_with_the_file_the_step_runs_it(self):
        result = self.run_as_written(step_file_path("settle", "check"))
        self.assertEqual(json.loads(result.outputs["decision"]), PUSH)
        self.assertEqual(result.errors(), [])
        self.assertEqual(result.summary, "Claude review: requested (push, by @octocat, pull request #42)\n")

    def test_without_the_file_the_step_writes_the_settle_check_failed_skip(self):
        self.assert_failed(self.run_as_written("/nonexistent/steps/settle.py"))

    def test_a_failed_checkout_writes_the_settle_check_failed_skip(self):
        self.assert_failed(self.run_as_written(step_file_path("settle", "check"), outcome="failure"))

    def test_missing_or_broken_helpers_leave_the_settle_check_failed_skip(self):
        for helpers_source in (None, "def broken(:\n"):
            with self.subTest(helpers=helpers_source), step_file_copy("settle", "check", helpers_source) as step_file:
                self.assert_failed(self.run_as_written(step_file))


class GivenTheSettleCheckFailedSkipIsWrittenInSeveralPlaces(unittest.TestCase):
    def test_the_job_output_fallback_the_wrapper_and_the_step_file_agree(self):
        failed = re.search(r"^FAILED = '(.*)'$", step_file_path("settle", "check").read_text(encoding="utf-8"), re.M)
        if failed is None:
            self.fail("steps/settle.py has no FAILED line")
        self.assertEqual(failed.group(1), compact({"decision": "skip", "reason": "settle-check-failed"}))
        self.assertIn(f"|| '{failed.group(1)}' }}}}", _yq(".jobs.settle.outputs.decision"))
        script, _ = step_script("settle", "check")
        self.assertIn(f"echo 'decision={failed.group(1)}' >>\"$GITHUB_OUTPUT\"", script)


if __name__ == "__main__":
    unittest.main()
