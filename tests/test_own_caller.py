"""This repository's own review caller. See "Reviews of this repository's pull requests" in the README."""

import re
import unittest

from harness import EXAMPLE, OWN_CALLER, _yq

# Every kind of review request the request decision can fire.
KINDS = ("opened", "marked-ready", "comment-command", "requested-reviewer", "push")


class OwnCallerTest(unittest.TestCase):
    def test_is_the_example_caller_byte_for_byte(self) -> None:
        self.assertEqual(OWN_CALLER.read_bytes(), EXAMPLE.read_bytes())

    def test_the_example_leaves_push_reviews_off(self) -> None:
        # Push reviews are opt-in: a repository that copies the example gets the same events as before.
        types = _yq(".on.pull_request.types[]", EXAMPLE).split()
        self.assertEqual(types, ["opened", "reopened", "ready_for_review", "review_requested"])

    def test_pins_the_shared_workflow_by_full_commit(self) -> None:
        uses = _yq(".jobs.review.uses", OWN_CALLER).strip()
        name, _, ref = uses.partition("@")
        self.assertEqual(name, "cipherstash/workflows/.github/workflows/claude-review.yml")
        self.assertRegex(ref, r"^[0-9a-f]{40}$")


class ConcurrencyTest(unittest.TestCase):
    def test_the_fire_group_names_the_calling_workflow(self) -> None:
        # The self-test and the real caller fire for the same pull request here; a shared group could drop a request.
        group = _yq(".jobs.fire.concurrency.group")
        self.assertIn("${{ github.workflow }}", group)

    def test_a_push_request_never_shares_a_group_with_another_kind(self) -> None:
        # GitHub keeps one running and one pending job per group, and a newly queued job cancels the pending one. Push
        # requests come on every push, so in a shared group a push could cancel a waiting comment command or
        # requested-reviewer request. A push may replace only another waiting push.
        groups = {kind: _fire_group(kind) for kind in KINDS}
        others = {group for kind, group in groups.items() if kind != "push"}
        self.assertEqual(len(others), 1, f"every kind but push should share one group per pull request: {groups}")
        self.assertNotIn(groups["push"], others, f"a push request shares a group with another kind: {groups}")

    def test_the_fire_group_names_the_pull_request_for_every_kind(self) -> None:
        for kind in KINDS:
            self.assertIn("-42", _fire_group(kind, number=42), f"the {kind} group does not name the pull request")


def _fire_group(kind: str, number: int = 42) -> str:
    """The fire job's concurrency group as GitHub would work it out for a decision of this kind. Knows only the few
    expressions the group may use, and fails on any other, so a change to the group must update this too."""
    values = {
        "github.workflow": "Code review",
        "github.repository": "cipherstash/example",
        "fromJSON(needs.decide.outputs.decision).pull_request.number": str(number),
        "fromJSON(needs.decide.outputs.decision).kind": kind,
    }
    group = _yq(".jobs.fire.concurrency.group").strip()

    def evaluate(match: re.Match[str]) -> str:
        expression = match.group(1).strip()
        if expression in values:
            return values[expression]
        # `<value> == '<literal>' && '<then>' || '<else>'`, GitHub's form of a conditional.
        conditional = re.fullmatch(r"(\S+) == '([^']*)' && '([^']*)' \|\| '([^']*)'", expression)
        if conditional and conditional.group(1) in values:
            name, literal, then, otherwise = conditional.groups()
            # GitHub compares strings ignoring case; `&&` gives `then` only when it is not empty.
            if values[name].lower() == literal.lower() and then:
                return then
            return otherwise
        raise AssertionError(f"the fire group uses an expression this test does not know: {expression}")

    return re.sub(r"\$\{\{(.*?)\}\}", evaluate, group)


if __name__ == "__main__":
    unittest.main()
