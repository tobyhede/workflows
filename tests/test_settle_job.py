"""The settle job's place in the review workflow: when it runs, what it holds, and how the fire and react jobs and the
workflow's decision output use its result."""

import re
import unittest

from harness import STEPS_DIR, Expression, _yq, compact, step_field

PUSH = {
    "decision": "fire",
    "kind": "push",
    "requester": "octocat",
    "pull_request": {"number": 42, "url": "https://github.com/cipherstash/example/pull/42"},
    "react": False,
    "before_sha": "1111111111111111111111111111111111111111",
    "head_sha": "2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d5e",
    "text": "Review pull request #42 in cipherstash/example.",
}
COMMENT = {**PUSH, "kind": "comment-command", "react": True, "comment_id": 7}
OPENED = {**PUSH, "kind": "opened"}
for kind_only in ("before_sha", "head_sha"):
    del COMMENT[kind_only]
    del OPENED[kind_only]
REQUESTED = {**OPENED, "kind": "requested-reviewer"}
SKIP = {"decision": "skip", "reason": "draft"}
SUPERSEDED = {"decision": "skip", "reason": "superseded"}
SETTLE_FAILED = {"decision": "skip", "reason": "settle-check-failed"}


def needs(decision, settle_result="skipped", settle_decision=None, decide_result="success", **more):
    """The needs context of a job after decide and settle, as GitHub gives it: a skipped job has empty outputs."""
    context = {
        "decide": {"result": decide_result, "outputs": {"decision": compact(decision)}},
        "settle": {
            "result": settle_result,
            "outputs": {} if settle_decision is None else {"decision": compact(settle_decision)},
        },
    }
    context.update(more)
    return context


def runs(job, context, cancelled=False):
    return Expression(_yq(f".jobs.{job}.if").strip(), {"needs": context, "cancelled": cancelled}).evaluate()


class SettleJobTest(unittest.TestCase):
    def test_it_runs_after_the_decide_job_only_for_a_push_fire(self):
        self.assertEqual(_yq(".jobs.settle.needs").strip(), "decide")
        self.assertTrue(runs("settle", needs(PUSH)))
        for decision in (OPENED, COMMENT, REQUESTED, SKIP, {"decision": "skip", "reason": "draft", "kind": "push"}):
            with self.subTest(decision=decision):
                self.assertFalse(runs("settle", needs(decision)))

    def test_it_holds_no_secrets(self):
        job = _yq(".jobs.settle | tojson")
        self.assertNotIn("secrets.", job)
        self.assertNotIn("secrets[", job)
        # Its only token is the job's own, which the job's permissions limit (see tests/test_permissions.py).
        self.assertEqual(step_field("settle", "check", ".env.GITHUB_TOKEN"), "${{ github.token }}")

    def test_it_has_no_concurrency_group_so_nothing_is_cancelled_or_kept_waiting(self):
        self.assertEqual(_yq(".jobs.settle.concurrency").strip(), "null")
        # The fire job's queue is unchanged: it waits, and never cancels.
        self.assertEqual(_yq('.jobs.fire.concurrency."cancel-in-progress"').strip(), "false")

    def test_its_step_gets_the_decide_jobs_decision_and_the_settle_wait(self):
        self.assertEqual(step_field("settle", "check", ".env.DECISION"), "${{ needs.decide.outputs.decision }}")
        self.assertEqual(step_field("settle", "check", ".env.SETTLE_MINUTES"), "${{ inputs.settle-minutes }}")
        self.assertEqual(step_field("settle", "check", '."continue-on-error"'), "true")

    def test_its_step_gets_the_review_agent_whose_attestations_count(self):
        self.assertEqual(step_field("settle", "check", ".env.REVIEW_AGENT"), "${{ inputs.review-agent }}")

    def test_the_settle_wait_is_an_input_of_five_minutes_by_default(self):
        self.assertEqual(_yq('.on.workflow_call.inputs."settle-minutes".type').strip(), "number")
        self.assertEqual(_yq('.on.workflow_call.inputs."settle-minutes".default').strip(), "5")

    def test_its_timeout_leaves_room_for_the_longest_wait_and_every_request(self):
        source = (STEPS_DIR / "settle.py").read_text(encoding="utf-8")
        # The reviews' page limit is shared with the self-test's check, so it is in the helper module.
        helpers = (STEPS_DIR / "helpers.py").read_text(encoding="utf-8")
        minutes = re.search(r"^MAX_MINUTES = ([0-9]+)$", source, re.M)
        pages = re.search(r"^MAX_REVIEW_PAGES = ([0-9]+)$", helpers, re.M)
        event_pages = re.search(r"^MAX_EVENT_PAGES = ([0-9]+)$", source, re.M)
        if minutes is None or pages is None or event_pages is None:
            self.fail("steps/ has no MAX_MINUTES, MAX_REVIEW_PAGES or MAX_EVENT_PAGES line")
        # The wait, then the shared helper's 30-second limit for each request: the pull request, each page of its
        # reviews, each page of its events, the ancestry comparison, the two comparisons with the base branch, and the
        # comparison of their two merge bases when they differ. Two minutes for the checkout.
        requests = 1 + int(pages.group(1)) + int(event_pages.group(1)) + 1 + 3
        needed = int(minutes.group(1)) + -(-requests * 30 // 60) + 2
        self.assertGreaterEqual(int(_yq('.jobs.settle."timeout-minutes"').strip()), needed)


class FireJobTest(unittest.TestCase):
    def test_it_waits_for_the_settle_job(self):
        self.assertEqual(_yq(".jobs.fire.needs[]").split(), ["decide", "settle"])

    def test_every_other_kind_fires_on_the_decision_alone(self):
        for decision in (OPENED, COMMENT, REQUESTED):
            with self.subTest(kind=decision["kind"]):
                self.assertTrue(runs("fire", needs(decision)))

    def test_a_push_fires_only_when_the_settle_job_passes_it_on(self):
        self.assertTrue(runs("fire", needs(PUSH, "success", PUSH)))
        for result, decision in (
            ("success", SUPERSEDED),
            ("success", SETTLE_FAILED),
            ("success", {"decision": "skip", "reason": "draft"}),
            ("success", {"decision": "skip", "reason": "closed"}),
            ("success", {"decision": "skip", "reason": "diff-unchanged"}),
            ("failure", PUSH),
            ("failure", None),
            ("skipped", None),
            ("cancelled", None),
        ):
            with self.subTest(result=result, decision=decision):
                self.assertFalse(runs("fire", needs(PUSH, result, decision)))

    def test_a_skip_never_fires(self):
        self.assertFalse(runs("fire", needs(SKIP)))

    def test_nothing_fires_in_a_cancelled_run_or_after_a_failed_decide_job(self):
        self.assertFalse(runs("fire", needs(OPENED), cancelled=True))
        self.assertFalse(runs("fire", needs(PUSH, "success", PUSH), cancelled=True))
        self.assertFalse(runs("fire", needs(OPENED, decide_result="failure")))

    def test_it_and_the_react_job_check_for_cancellation_not_success(self):
        # A condition with no status function gets GitHub's success(), which is false once any job before it was
        # skipped, as the settle job is for every kind but Push: the fire and react jobs would then never run.
        for job in ("fire", "react"):
            with self.subTest(job=job):
                self.assertTrue(_yq(f".jobs.{job}.if").strip().startswith("${{ !cancelled()"))

    def test_it_sends_the_decide_jobs_decision(self):
        # The settle job passes a Push request on unchanged, so the request text is always the decide job's.
        self.assertEqual(step_field("fire", "send", ".env.DECISION"), "${{ needs.decide.outputs.decision }}")


class ReactJobTest(unittest.TestCase):
    def context(self, sent="true", fire_result="success", decision=COMMENT):
        fire = {"result": fire_result, "outputs": {"sent": sent} if sent else {}}
        return needs(decision, fire=fire)

    def test_a_sent_comment_command_gets_its_reaction_though_the_settle_job_was_skipped(self):
        self.assertTrue(runs("react", self.context()))

    def test_no_reaction_without_a_sent_request_or_in_a_cancelled_run(self):
        self.assertFalse(runs("react", self.context(sent="")))
        self.assertFalse(runs("react", self.context(sent="", fire_result="skipped")))
        self.assertFalse(runs("react", self.context(), cancelled=True))

    def test_no_reaction_for_a_request_that_does_not_ask_for_one(self):
        for decision in (OPENED, PUSH, REQUESTED):
            with self.subTest(kind=decision["kind"]):
                self.assertFalse(runs("react", self.context(decision=decision)))


class DecisionOutputTest(unittest.TestCase):
    def output(self, context):
        value = _yq(".on.workflow_call.outputs.decision.value").strip()
        jobs = {name: {"outputs": job["outputs"]} for name, job in context.items()}
        return Expression(value, {"jobs": jobs}).render()

    def test_it_is_the_settle_jobs_decision_for_a_push(self):
        for decision in (PUSH, SUPERSEDED, SETTLE_FAILED):
            with self.subTest(decision=decision):
                self.assertEqual(self.output(needs(PUSH, "success", decision)), compact(decision))

    def test_it_is_the_settle_check_failed_skip_for_a_push_whose_settle_job_left_no_output(self):
        # Such as a settle job whose runner was lost: the decide job's fire must not stand, as fire was skipped.
        context = needs(PUSH, "failure")
        context["settle"]["outputs"] = {"decision": ""}
        self.assertEqual(self.output(context), compact(SETTLE_FAILED))

    def test_it_is_the_decide_jobs_decision_for_every_other_kind_and_a_skip(self):
        for decision in (OPENED, COMMENT, REQUESTED, SKIP):
            with self.subTest(decision=decision):
                self.assertEqual(self.output(needs(decision)), compact(decision))


if __name__ == "__main__":
    unittest.main()
