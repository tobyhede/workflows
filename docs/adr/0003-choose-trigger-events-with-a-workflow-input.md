# Choose trigger events with a workflow input

Each repository needs to choose which trigger events lead to a review, for example a review when a pull request is opened but not when a draft is marked ready. Before this, the only setting was the event types in the caller's `on:` block, and the shared rules always treated opened, reopened and marked ready as one kind, Ready, and always skipped drafts. So we split Ready into **Opened** and **Marked ready**, and added two workflow inputs: `trigger-events`, the trigger events a repository accepts, and `review-drafts`, which lets Opened review a draft.

- `trigger-events` is a comma-separated list of `opened`, `marked-ready`, `comment-command`, `requested-reviewer` and `push`, matched ignoring spaces and case. A trigger event that is left out is skipped, and the run ends green with the reason `trigger-event-off`.
- A name that is not a trigger event, such as `ready` or a typo, skips every trigger event as `trigger-events-invalid` and shows an error in the run, as `comment-command-invalid` does. Ignoring the bad name would turn a trigger event off without anyone noticing.
- Unset, `trigger-events` accepts every trigger event the caller's `on:` block delivers. So a caller that is not changed keeps its current behaviour, including Push for a caller that already lists `synchronize`.
- `review-drafts` is false by default. When it is true, a draft is reviewed when it is opened, and again when it is marked ready unless the repository leaves out `marked-ready`.

## Considered options

- **The caller's `on:` block alone.** This needs no new code, but each repository's `on:` block and `if:` filter would drift apart from the example, and drafts could still never be reviewed when they are opened, because the shared rules skip them.
- **A file in each repository, such as `.github/claude-review.yml`.** This keeps the setting out of the workflow file, but the shared workflow would need to check out the repository or read the file through the API, which needs more permissions and adds a step that can fail.

## Consequences

- **The `on:` block still controls which events start a run.** GitHub starts a reusable workflow only for the events its caller lists, so `trigger-events` can only narrow what `on:` delivers. The example caller leaves out `synchronize`, so a push starts no run and costs nothing on a private repository. A repository that wants Push adds `synchronize` to `on:` and `push` to `trigger-events`.
- **Routine trigger is now called Trigger endpoint** in the docs, so that trigger event, review request and trigger endpoint read as one sequence. The `routine-trigger-id` input and the `CLAUDE_ROUTINE_TRIGGER_ID` variable keep their names, so no caller breaks.
