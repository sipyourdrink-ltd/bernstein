---
title: The issue shelf
description: How issues get advertised as available, what each label means, and why an issue loses its advertisement.
---

# The issue shelf

The **shelf** is the set of open issues advertised as available to work on. An issue is
on the shelf when it carries `help wanted` or `up-for-grabs`, plus `good first issue` /
`beginner-friendly` when it is small and has a starting point written into the body.

Those labels used to be applied by hand, which failed in both directions: issues that
were ready sat unadvertised for weeks, and issues somebody had already started kept
their advertisement and sent a second contributor into a collision.
`scripts/issue_shelf.py` decides them on a fixed rule instead.

## What you can rely on as a contributor

| If an issue shows | It means |
|---|---|
| `help wanted` / `up-for-grabs` | Advertised as available. Check the discussion and linked PRs before starting. |
| `good first issue` / `beginner-friendly` | Also `size/xs` or `size/s`, and the body has a `Where to start` section. |
| None of the above, and it is open | Somebody holds it, or it is not ready to hand out yet. |

An advertisement disappearing is not a rejection. It means the issue became held —
usually because someone was assigned, or a pull request now closes it.

## When an issue comes off the shelf

The script removes the bait labels as soon as any of these is true, and it checks them
before it checks anything else:

| Signal | Why it counts as taken |
|---|---|
| An assignee | The explicit record. |
| An open PR whose body uses a closing keyword (`close`, `closes`, `closed`, `fix`, `fixes`, `fixed`, `resolve`, `resolves`, `resolved`) | Work explicitly claims the issue. |
| `reserved`, `blocked`, `needs-better-brief`, `fleet-blocked`, `fleet-running` | A hold was set deliberately. |
| `roadmap` | A tracking issue, not a unit of work. |

Closing references accept `#N`, `owner/repo#N`, or
`https://github.com/owner/repo/issues/N`. Qualified references count only when the
repository matches the one being scanned, ignoring case. A reference to another
repository does not claim the same-numbered local issue.

`no-bait` is the human veto: an issue carrying it is never advertised by the script. The
veto only blocks adding labels: the signals above still remove them. The script does not
detect a bait label removed by hand, so add `no-bait` yourself to keep an issue off the
shelf.

## When an issue goes onto the shelf

Only if none of the claim, hold or uncertainty signals applies **and** it is ready to hand to
somebody who has never seen the codebase:

- a size label, and that size is `size/xs`, `size/m` or smaller — anything larger is not
  a single evening, and slicing it further beats describing it better;
- a milestone;
- acceptance criteria in the body;
- a named file, path or symbol to start from.

`good first issue` / `beginner-friendly` are added on top only when the size is `size/xs`
or `size/s` and the body has a `Where to start` heading.

An issue failing any of these is reported with the specific reason and left alone. The
script never writes a bait label onto an issue whose brief would waste a contributor's
evening.

## When uncertainty holds additions

After checking the proven removal signals above, any of these makes an issue
**UNPROVEN**: the script adds nothing, removes nothing, and reports it for review.

- An open PR body mentions the local issue without a closing keyword, including
  `Refs #N`, `part of #N`, `towards #N`, qualified references and issue URLs. This may
  describe partial implementation or context; it does not prove the issue is free or
  fully claimed. Only open PRs are collected.
- `needs-owner` is present: an owner decision is pending before work can be advertised.
- Somebody who is neither a bot nor the maintainer commented within the last 14 days.
  "I'll take this" and "does this still happen?" do not prove the same intent.

These signals preserve invitation labels already placed by a human. An assignee,
explicit closing PR, deliberate hold or tracking label still takes precedence and
removes invitations. Review an ambiguous case and record the decision with an explicit
assignment, hold or `no-bait` when appropriate; the script does not infer intent from
the surrounding prose.

## Running it

Report-only. Changes nothing, needs no write access:

```bash
uv run python scripts/issue_shelf.py
```

Apply the decisions:

```bash
uv run python scripts/issue_shelf.py --apply
```

The workflow is configured to report every six hours and on issue events when enabled,
and writes the result to the workflow summary. Applying is a manual dispatch with
`apply: true`.

If the repo does not define every control label, including `needs-owner`, the report-only form
prints a warning and still reports, and `--apply` refuses to write (exit 2). A label the
repo has never created cannot be on an issue, so the branch that reads it never runs —
the guard is present in the source and inert in the run, and the shelf would advertise
exactly the work those labels protect.
