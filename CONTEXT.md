# CipherStash shared workflows

Reusable GitHub Actions workflows shared by CipherStash repositories, starting with asking Claude to review a pull request.

## Language

**Review request**:
A GitHub event that asks for a Claude review of one pull request: the pull request becoming ready, a comment command, a requested reviewer, or a push.
_Avoid_: trigger, review trigger

**Ready**:
The review request made when a non-draft pull request is opened or reopened, or a draft is marked ready for review. A pull request opened with the review agent already requested makes a **Requested reviewer** request instead.
_Avoid_: auto review

**Comment command**:
The review request made by a member's comment whose first line starts, with no leading whitespace, with `@cipherstash-agent review`, or with the command the calling repository chose instead; the rest of the comment is the request's instructions.
_Avoid_: mention, slash command

**Requested reviewer**:
The review request made by requesting a review from the review agent in a pull request's Reviewers box.
_Avoid_: assigned reviewer

**Push**:
The review request made when commits are pushed to a pull request that is ready (not a draft). It asks for a review of the commits pushed, and of an earlier push's commits that got no review of their own, with the whole pull request as context. It is sent only after the settle wait. A caller turns it on by listing the pull request `synchronize` event.
_Avoid_: sync, update, review on push

**Settle wait**:
The minutes a Push request waits before it is sent, so a burst of pushes gets one review (5 by default, set by the `settle-minutes` input). After the wait, the request is sent only if the pull request is still open and ready and no newer commit was pushed; otherwise it is skipped as superseded, draft or closed. A push that changes nothing a reviewer needs to see is also skipped, as `diff-unchanged`: see **Unchanged push**. The one review covers the earlier pushes' commits too, because a Push request asks for every change not yet reviewed. A newer push supersedes even when its own request is skipped, such as a bot's push; then no review is sent, and the commits are reviewed with the next push that is.
_Avoid_: debounce, delay, cooldown

**Superseded push**:
A push whose Push request is not sent because a newer push came during the settle wait. Its commits are reviewed with the next Push request that is sent, which starts from the last commit the review agent's review covered.
_Avoid_: skipped push, look-back

**Unchanged push**:
A push that leaves the pull request adding and removing the same lines, at the same places, as at the commit named by the review agent's last review attestation, when that commit is the commit before the push or an ancestor of it, and the pull request's base branch has not changed since that review started. Examples are a clean rebase, a clean merge of the base branch and an empty commit. After the settle wait it is skipped as `diff-unchanged`. With no such attestation, a push is never unchanged, and anything but a clear and complete answer from GitHub sends the review.
_Avoid_: no-op push, trivial rebase

**Team member**:
A member of the GitHub team allowed to make review requests (by default `@cipherstash/developers`); with team authorization, the default, nobody else can cause a review.
_Avoid_: member, collaborator, maintainer

**Repository owner**:
The user account that owns a personal repository, as the event's `repository.owner.login` names it; with owner authorization, the only person who can cause a review there, and no team is checked.
_Avoid_: admin, maintainer

**Authorization**:
Who may make review requests for a repository: team authorization (team members, checked with the membership GitHub App) or owner authorization (the repository owner, with no App and no lookup).
_Avoid_: permission, access mode

**Review agent**:
The `cipherstash-agent` GitHub account that people mention or request to ask for a review, and under which the review is posted.
_Avoid_: bot, Claude user

**Routine trigger**:
The Claude code-review routine's endpoint (`trig_…`) that a review request fires to start a review session.
_Avoid_: trigger, webhook
