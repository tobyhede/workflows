"""The decide job's first step, run as the workflow writes it: the decision's input it builds from the run."""

import json
import unittest

from harness import ROOT, RUN_URL, _yq, run_decide, step_field

CASES = ROOT / "request-decision" / "cases"
CASE = CASES / "ready-review-agent-author-fires-without-lookup"
# A team member's pull request comment, before the membership lookup.
COMMENT_CASE = CASES / "comment-command-looks-up-membership"


class GivenAReadyRequestByTheReviewAgent(unittest.TestCase):
    def decide(self, **runner):
        event = json.loads((CASE / "input.json").read_text(encoding="utf-8"))["event"]
        result = run_decide(event, "pull_request", runner=runner)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.outputs["decision"])

    def test_the_request_text_includes_a_link_to_this_run_attempt(self):
        text = self.decide()["text"]
        self.assertTrue(text.endswith(f"\n\nSent by workflow run: {RUN_URL}"), text)

    def test_without_the_runs_details_the_request_is_sent_without_the_link(self):
        for name in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"):
            with self.subTest(missing=name):
                decision = self.decide(**{name: None})
                self.assertEqual(decision["decision"], "fire")
                self.assertNotIn("Sent by workflow run", decision["text"])


class GivenAPullRequestComment(unittest.TestCase):
    def decide(self, body, **env):
        event = json.loads((COMMENT_CASE / "input.json").read_text(encoding="utf-8"))["event"]
        event["comment"]["body"] = body
        result = run_decide(event, "issue_comment", **env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.outputs["decision"])

    def test_the_configured_comment_command_asks_for_a_membership_lookup(self):
        decision = self.decide("@project-helper inspect Focus on retries", COMMENT_COMMAND="@project-helper inspect")
        self.assertEqual(decision, {"decision": "lookup", "requester": "octocat"})

    def test_with_a_configured_command_the_default_command_is_not_a_command(self):
        decision = self.decide("@cipherstash-agent review", COMMENT_COMMAND="@project-helper inspect")
        self.assertEqual(decision, {"decision": "skip", "reason": "not-a-command"})

    def test_without_a_configured_command_the_default_command_still_works(self):
        for env in ({}, {"COMMENT_COMMAND": ""}):
            with self.subTest(env=env):
                decision = self.decide("@cipherstash-agent review", **env)
                self.assertEqual(decision, {"decision": "lookup", "requester": "octocat"})

    def test_the_step_reads_the_configured_command_from_the_input(self):
        self.assertEqual(step_field("decide", "first", ".env.COMMENT_COMMAND"), "${{ inputs.comment-command }}")

    def test_the_input_is_optional_and_empty_by_default(self):
        inputs = '.on.workflow_call.inputs."comment-command"'
        self.assertEqual(_yq(f"{inputs}.type").strip(), "string")
        self.assertIn(_yq(f"{inputs}.required").strip(), ("false", "null"))
        self.assertEqual(_yq(f"{inputs}.default").strip(), "")


if __name__ == "__main__":
    unittest.main()
