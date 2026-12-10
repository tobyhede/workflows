"""The decide job's first step, run as the workflow writes it: the decision's input it builds from the run."""

import json
import unittest

from harness import README, ROOT, RUN_URL, _yq, readme_after, run_decide, step_field, yaml_block_query

CASES = ROOT / "request-decision" / "cases"
CASE = CASES / "opened-review-agent-author-fires-without-lookup"
# A team member's draft, opened, before the membership lookup.
DRAFT_CASE = CASES / "opened-draft-skips"
# A team member's pull request comment, before the membership lookup.
COMMENT_CASE = CASES / "comment-command-looks-up-membership"


def assert_optional_string_input(test, name):
    """Checks that the reusable workflow's input name is an optional string, empty by default."""
    inputs = f'.on.workflow_call.inputs."{name}"'
    test.assertEqual(_yq(f"{inputs}.type").strip(), "string")
    test.assertIn(_yq(f"{inputs}.required").strip(), ("false", "null"))
    test.assertEqual(_yq(f"{inputs}.default").strip(), "")


def decide(test, case, event_name, edit=None, runner=None, **env):
    """Runs the decide step on the event of the saved case, changed by edit when given, and returns its decision."""
    event = json.loads((case / "input.json").read_text(encoding="utf-8"))["event"]
    if edit is not None:
        edit(event)
    result = run_decide(event, event_name, runner=runner, **env)
    test.assertEqual(result.returncode, 0, result.stdout + result.stderr)
    return json.loads(result.outputs["decision"])


class GivenAnOpenedRequestByTheReviewAgent(unittest.TestCase):
    def decide(self, **runner):
        return decide(self, CASE, "pull_request", runner=runner)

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
        return decide(self, COMMENT_CASE, "issue_comment", edit=lambda event: event["comment"].update(body=body), **env)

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
        assert_optional_string_input(self, "comment-command")


class GivenTheTriggerEventsInput(unittest.TestCase):
    """The decision's own rules for trigger-events are in the saved cases (trigger-events-* and owner-trigger-events-*).
    These tests check that the decide job passes the input to the decision."""

    def decide(self, case, event_name, **env):
        event = json.loads((CASES / case / "input.json").read_text(encoding="utf-8"))["event"]
        result = run_decide(event, event_name, **env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.outputs

    def test_a_trigger_event_left_out_skips_without_a_lookup(self):
        outputs = self.decide(COMMENT_CASE.name, "issue_comment", TRIGGER_EVENTS="opened, push")
        self.assertEqual(json.loads(outputs["decision"]), {"decision": "skip", "reason": "trigger-event-off"})
        self.assertEqual(outputs["needs-lookup"], "false")

    def test_a_trigger_event_listed_asks_for_a_membership_lookup(self):
        outputs = self.decide(COMMENT_CASE.name, "issue_comment", TRIGGER_EVENTS="Comment-Command")
        self.assertEqual(json.loads(outputs["decision"]), {"decision": "lookup", "requester": "octocat"})

    def test_an_unknown_name_skips_as_invalid(self):
        outputs = self.decide("opened-looks-up-membership", "pull_request", TRIGGER_EVENTS="ready")
        self.assertEqual(json.loads(outputs["decision"]), {"decision": "skip", "reason": "trigger-events-invalid"})

    def test_unset_or_empty_accepts_every_trigger_event(self):
        for env in ({}, {"TRIGGER_EVENTS": ""}):
            with self.subTest(env=env):
                outputs = self.decide("push-looks-up-membership", "pull_request", **env)
                self.assertEqual(json.loads(outputs["decision"]), {"decision": "lookup", "requester": "octocat"})

    def test_the_step_reads_the_input(self):
        self.assertEqual(step_field("decide", "first", ".env.TRIGGER_EVENTS"), "${{ inputs.trigger-events }}")

    def test_the_input_is_optional_and_empty_by_default(self):
        assert_optional_string_input(self, "trigger-events")


class TheReadmeTriggerEventsTest(unittest.TestCase):
    """The README's section on choosing the trigger events."""

    def setUp(self):
        after = readme_after("#### Choosing the trigger events")
        if after is None:
            self.fail("the README has no section on choosing the trigger events")
        self.section = after.split("\n#", 1)[0]

    def test_shows_the_review_on_open_only_setup(self):
        result = yaml_block_query(self.section, '.jobs.review.with."trigger-events"')
        if result is None:
            self.fail("the section has no yaml block")
        self.assertEqual(result, "opened, comment-command, requested-reviewer")

    def test_names_both_skip_reasons(self):
        readme = README.read_text(encoding="utf-8")
        for reason in ("trigger-event-off", "trigger-events-invalid"):
            with self.subTest(reason=reason):
                self.assertIn(f"`{reason}`", self.section)
                self.assertIn(f"| `{reason}` |", readme)

    def test_says_how_to_turn_on_push(self):
        self.assertIn("`synchronize`", self.section)
        self.assertIn("`push`", self.section)


class GivenADraftOpened(unittest.TestCase):
    def decide(self, **env):
        return decide(self, DRAFT_CASE, "pull_request", **env)

    def test_with_review_drafts_it_asks_for_a_membership_lookup(self):
        self.assertEqual(self.decide(REVIEW_DRAFTS="true"), {"decision": "lookup", "requester": "octocat"})

    def test_without_review_drafts_it_skips_as_a_draft(self):
        # The default a real run passes, and no value at all.
        for env in ({}, {"REVIEW_DRAFTS": None}):
            with self.subTest(env=env):
                self.assertEqual(self.decide(**env), {"decision": "skip", "reason": "draft"})

    def test_the_step_reads_review_drafts_from_the_input(self):
        self.assertEqual(step_field("decide", "first", ".env.REVIEW_DRAFTS"), "${{ inputs.review-drafts }}")

    def test_the_input_is_an_optional_boolean_false_by_default(self):
        inputs = '.on.workflow_call.inputs."review-drafts"'
        self.assertEqual(_yq(f"{inputs}.type").strip(), "boolean")
        self.assertIn(_yq(f"{inputs}.required").strip(), ("false", "null"))
        self.assertEqual(_yq(f"{inputs}.default").strip(), "false")


if __name__ == "__main__":
    unittest.main()
