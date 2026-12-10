"""The example caller, examples/claude-review.yml: which events its calling job's `if:` lets through."""

import unittest

from harness import EXAMPLE, Expression, _yq
from test_self_test import COMMANDS, NOT_COMMANDS, comment_event, context_of, decision_for, event


def runs(payload):
    """Whether the example's calling job starts for the payload."""
    return Expression(_yq(".jobs.review.if", EXAMPLE).strip(), context_of(payload)).evaluate()


class ExampleCallerTest(unittest.TestCase):
    def test_every_comment_command_starts_the_job(self):
        for body in COMMANDS:
            with self.subTest(body=body):
                self.assertTrue(runs(comment_event(body)))

    def test_a_configured_comment_command_starts_the_job(self):
        for body in ("@project-helper inspect Focus on retries", "@project-helper inspect"):
            with self.subTest(body=body):
                self.assertTrue(runs(comment_event(body)))

    def test_every_pull_request_comment_starts_the_job_whatever_it_says(self):
        # The shared workflow decides what is a comment command, and who may make one.
        for body in (*NOT_COMMANDS, "thanks @cipherstash-agent", "Please do this.\n@cipherstash-agent review", None):
            with self.subTest(body=body):
                self.assertTrue(runs(comment_event(body)))

    def test_a_comment_by_a_bot_starts_no_job(self):
        # The shared workflow skips every bot comment, even a command, with the reason `bot`, so starting a run for one
        # gains nothing.
        for body in ("@cipherstash-agent review", "Coverage report"):
            with self.subTest(body=body):
                self.assertEqual(decision_for(comment_event(body, author_type="Bot"))["decision"], "skip")
                self.assertFalse(runs(comment_event(body, author_type="Bot")))

    def test_the_comment_filter_names_no_command_or_account(self):
        condition = _yq(".jobs.review.if", EXAMPLE)
        separator = "&& (github.event.action != 'review_requested'"
        # Without the separator, the split would check the whole condition and miss a filter added after it.
        self.assertIn(separator, condition)
        comment_filter = condition.split(separator)[0]
        self.assertIn("github.event.issue.pull_request", comment_filter)
        self.assertNotIn("@", comment_filter)
        self.assertNotIn("comment.body", comment_filter)

    def test_no_comment_it_drops_is_a_comment_command(self):
        # The filter may let through comments the shared workflow then skips, but must never drop a command.
        for body in COMMANDS + NOT_COMMANDS:
            with self.subTest(body=body):
                if decision_for(comment_event(body))["decision"] == "fire":
                    self.assertTrue(runs(comment_event(body)))

    def test_a_comment_on_a_plain_issue_starts_no_job(self):
        self.assertFalse(runs(comment_event(on_pull_request=False)))

    def test_opening_with_the_review_agent_requested_starts_no_job(self):
        # The pinned release, v1.0.0, has no review-agent-requested skip, so it would review both the opening and the
        # Requested reviewer request GitHub sends with it. The Requested reviewer request starts the one review.
        for requested in (["cipherstash-agent"], ["monalisa", "CipherStash-Agent"]):
            for draft in (False, True):
                with self.subTest(requested=requested, draft=draft):
                    self.assertFalse(runs(event("opened", draft=draft, requested=requested)))
        self.assertTrue(runs(event("review_requested", reviewer="cipherstash-agent", requested=["cipherstash-agent"])))

    def test_opening_with_other_reviewers_or_marking_ready_with_the_agent_requested_starts_the_job(self):
        self.assertTrue(runs(event("opened", requested=["monalisa"])))
        for action in ("reopened", "ready_for_review"):
            with self.subTest(action=action):
                self.assertTrue(runs(event(action, requested=["cipherstash-agent"])))

    def test_opened_starts_the_job_and_only_review_requests_for_the_review_agent_do(self):
        self.assertTrue(runs(event("opened")))
        self.assertTrue(runs(event("review_requested", reviewer="cipherstash-agent")))
        self.assertFalse(runs(event("review_requested", reviewer="monalisa")))


if __name__ == "__main__":
    unittest.main()
