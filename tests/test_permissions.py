"""Which permissions the review workflow's jobs hold, and what its callers grant them.

A reusable workflow's jobs can hold no more than the job that calls them, and GitHub refuses to start the workflow if
any of its jobs asks for more, so the example caller, this repository's own caller and the self-test must grant exactly
what the react and settle jobs hold between them.
"""

import pathlib
import unittest

from harness import EXAMPLE, OWN_CALLER, SELF_TEST, WORKFLOW, _yq

# Adding a reaction to a pull request's conversation comment needs pull-requests: write. With issues: write alone,
# GitHub answered HTTP 403 on the first live comment command (run 44665882864).
REACT_PERMISSIONS = ["issues=write", "pull-requests=write"]
# The settle job reads the pull request, its reviews and its events after the settle wait, and compares commits, for the
# unchanged-push check: GitHub's compare endpoint needs contents: read.
SETTLE_PERMISSIONS = ["contents=read", "issues=read", "pull-requests=read"]
# What a caller grants: the react job's, and the settle job's contents: read (its issues: read and pull-requests: read
# are covered by the react job's issues: write and pull-requests: write).
CALLER_PERMISSIONS = ["contents=read", "issues=write", "pull-requests=write"]


def permissions(path: str, workflow: pathlib.Path) -> list[str]:
    entries = _yq(f'{path}.permissions | to_entries | map(.key + "=" + .value) | .[]', workflow).split()
    return sorted(entries)


class PermissionsTest(unittest.TestCase):
    def test_the_react_job_can_react_to_a_pull_request_comment(self) -> None:
        self.assertEqual(permissions(".jobs.react", WORKFLOW), REACT_PERMISSIONS)

    def test_the_settle_job_can_only_read(self) -> None:
        self.assertEqual(permissions(".jobs.settle", WORKFLOW), SETTLE_PERMISSIONS)

    def test_the_other_jobs_hold_no_permissions(self) -> None:
        jobs = _yq(".jobs | keys | .[]").split()
        for job in jobs:
            if job in ("react", "settle"):
                continue
            with self.subTest(job=job):
                self.assertEqual(_yq(f".jobs.{job}.permissions | length").strip(), "0")

    def test_what_a_caller_grants_covers_the_react_and_settle_jobs(self) -> None:
        granted = dict(entry.split("=") for entry in CALLER_PERMISSIONS)
        for entry in REACT_PERMISSIONS + SETTLE_PERMISSIONS:
            scope, level = entry.split("=")
            with self.subTest(permission=entry):
                # Write includes read.
                self.assertIn(granted.get(scope), (level, "write"))

    def test_the_example_caller_grants_what_the_jobs_hold(self) -> None:
        self.assertEqual(permissions(".jobs.review", EXAMPLE), CALLER_PERMISSIONS)
        self.assertEqual(_yq(".permissions | length", EXAMPLE).strip(), "0")

    def test_this_repositorys_own_caller_grants_what_the_jobs_hold(self) -> None:
        self.assertEqual(permissions(".jobs.review", OWN_CALLER), CALLER_PERMISSIONS)

    def test_the_self_test_grants_what_the_jobs_hold(self) -> None:
        self.assertEqual(permissions(".jobs.review", SELF_TEST), CALLER_PERMISSIONS)


if __name__ == "__main__":
    unittest.main()
