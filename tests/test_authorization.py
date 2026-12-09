"""Who may request a review: a team member (team authorization, the default), or, on a repository owned by a user
account, the repository's owner (owner authorization), which needs no membership App and makes no membership lookup.

The decision's own rules are in the saved cases under request-decision/cases/ (owner-*, team-authorization-* and
unknown-authorization-*). These tests check how the workflow passes the setting to the decision, and that the
membership App is needed only for team authorization.
"""

import json
import re
import subprocess
import unittest

from harness import ROOT, _yq, run_decide, step_field

CASES = ROOT / "request-decision" / "cases"
README = ROOT / "README.md"


def decide(case, authorization):
    """Runs the decide job's first step, as the workflow writes it, on the event of a saved case, with the given
    authorization input. Returns the step's outputs."""
    event = json.loads((CASES / case / "input.json").read_text(encoding="utf-8"))["event"]
    result = run_decide(event, "issue_comment", AUTHORIZATION=authorization)
    if result.returncode != 0:
        raise AssertionError(result.stdout + result.stderr)
    return result.outputs


class TheAuthorizationInputTest(unittest.TestCase):
    def test_is_an_optional_string_that_defaults_to_team(self):
        self.assertEqual(_yq(".on.workflow_call.inputs.authorization.type").strip(), "string")
        self.assertEqual(_yq(".on.workflow_call.inputs.authorization.required").strip(), "false")
        self.assertEqual(_yq(".on.workflow_call.inputs.authorization.default").strip(), "team")

    def test_reaches_the_first_decision_through_the_environment(self):
        self.assertEqual(step_field("decide", "first", ".env.AUTHORIZATION"), "${{ inputs.authorization }}")


class GivenOwnerAuthorization(unittest.TestCase):
    def test_the_owners_comment_command_fires_without_a_lookup(self):
        outputs = decide("owner-comment-command-by-the-owner-fires-without-lookup", "owner")
        self.assertEqual(json.loads(outputs["decision"])["decision"], "fire")
        self.assertEqual(outputs["needs-lookup"], "false")

    def test_another_users_comment_command_skips_without_a_lookup(self):
        outputs = decide("owner-comment-command-by-another-user-skips", "owner")
        self.assertEqual(json.loads(outputs["decision"]), {"decision": "skip", "reason": "not-the-repository-owner"})
        self.assertEqual(outputs["needs-lookup"], "false")


class GivenTeamAuthorization(unittest.TestCase):
    def test_the_same_comment_command_asks_for_a_membership_lookup(self):
        outputs = decide("owner-comment-command-by-the-owner-fires-without-lookup", "team")
        self.assertEqual(json.loads(outputs["decision"]), {"decision": "lookup", "requester": "octocat"})
        self.assertEqual(outputs["needs-lookup"], "true")


class TheMembershipAppTest(unittest.TestCase):
    def test_its_client_id_is_optional(self):
        self.assertEqual(_yq('.on.workflow_call.inputs."app-client-id".required').strip(), "false")

    def test_its_private_key_is_optional(self):
        self.assertEqual(_yq(".on.workflow_call.secrets.CLAUDE_REVIEW_APP_PRIVATE_KEY.required").strip(), "false")

    def test_the_routine_token_stays_required(self):
        self.assertEqual(_yq(".on.workflow_call.secrets.CLAUDE_ROUTINE_TOKEN.required").strip(), "true")

    def test_no_token_is_created_without_a_client_id(self):
        # The lookup step then sees a skipped token step and reports lookup-failed (tests/test_lookup.py), so missing
        # credentials can never authorize a request.
        condition = step_field("decide", "app-token", ".if")
        self.assertIn("steps.first.outputs.needs-lookup == 'true'", condition)
        self.assertIn("inputs.app-client-id != ''", condition)


class ThePersonalRepositoryCallerTest(unittest.TestCase):
    """The README's minimal caller for a personal repository."""

    def caller(self, query):
        text = README.read_text(encoding="utf-8")
        _, heading, after = text.partition("### Adding it to a personal repository\n")
        self.assertTrue(heading, "the README has no personal repository section")
        match = re.search(r"```yaml\n(.*?)```", after, re.DOTALL)
        if match is None:
            self.fail("the personal repository section has no yaml block")
        result = subprocess.run(
            ["yq", "-r", query, "-"], input=match.group(1), capture_output=True, text=True, check=True
        )
        return result.stdout.strip()

    def test_uses_owner_authorization(self):
        self.assertEqual(self.caller(".jobs.review.with.authorization"), "owner")

    def test_passes_no_membership_app(self):
        self.assertEqual(self.caller('.jobs.review.with | has("app-client-id")'), "false")
        self.assertEqual(self.caller('.jobs.review.secrets | has("CLAUDE_REVIEW_APP_PRIVATE_KEY")'), "false")

    def test_passes_the_routine_settings(self):
        self.assertEqual(self.caller('.jobs.review.with."routine-trigger-id"'), "${{ vars.CLAUDE_ROUTINE_TRIGGER_ID }}")
        self.assertEqual(
            self.caller(".jobs.review.secrets.CLAUDE_ROUTINE_TOKEN"), "${{ secrets.CLAUDE_ROUTINE_TOKEN }}"
        )

    def test_keeps_the_default_comment_command(self):
        self.assertEqual(self.caller('.jobs.review.with | has("review-agent")'), "false")
        self.assertIn("contains(github.event.comment.body, '@cipherstash-agent')", self.caller(".jobs.review.if"))

    def test_listens_to_every_kind_of_review_request(self):
        self.assertEqual(
            self.caller(".on.pull_request.types | join(\",\")"), "opened,reopened,ready_for_review,review_requested"
        )
        self.assertEqual(self.caller(".on.issue_comment.types | join(\",\")"), "created")

    def test_grants_what_the_react_job_holds(self):
        self.assertEqual(
            self.caller('.jobs.review.permissions | to_entries | map(.key + "=" + .value) | join(",")'),
            "issues=write,pull-requests=write",
        )
        self.assertEqual(self.caller(".permissions | length"), "0")


if __name__ == "__main__":
    unittest.main()
