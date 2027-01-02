# Upgrading from 1.x to 2.0

[README](../README.md) | **English** | [日本語](ja/upgrading-to-2.0.md)

2.0 does the same job, from a request to a reviewed change, but the commands now
keep the order themselves, writing runs are guarded, and every decision is
recorded. You still ask in plain words. What changes for you:

- you must say once how your tests are run;
- your configuration file is converted, and 1.x cannot read it afterwards;
- work that is under way in 1.x does not carry over;
- most commands have new names, which matters only if you type them yourself.

## Before you upgrade

1. **Finish or drop what is under way.** 2.0 does not continue a workflow or a
   Project of 1.x. End the 1.x sessions too: once the configuration is converted,
   one still open no longer understands it, and may go on with the defaults.
2. **Check your CLIs.** 2.0 needs Claude Code or Codex for the writing roles. On
   native Windows only Claude Code can write; Codex can still review there.
   Antigravity's `agy` can no longer implement, fix or review.
3. **Know your test command**, such as `npm test` or `python -m pytest`.

## Upgrade

```bash
claude plugin marketplace update dev-orchestra   # Claude Code
claude plugin update dev-orchestra
codex plugin marketplace upgrade                 # Codex
codex plugin add dev-orchestra@dev-orchestra
```

A checkout: `git pull`, and run the install script again if you installed a copy.
Then open a **new** session: a resumed one would go on in its 1.x workflow's
directory.

1. Ask for `dev-orchestra config show`. This converts the configuration and says
   what became of it.
2. Tell it how your tests are run. It records that with
   `dev-orchestra config set tests.commands '[["npm", "test"]]' --note '…'`. For
   more than one repository use `tests.repositories`
   ([Configuration](configuration.md#every-key)).
3. Ask for `dev-orchestra doctor`. If it calls the reply-language hooks stale, run
   `dev-orchestra hooks install`.

## Your configuration

The first 2.0 command that reads a 1.x file rewrites it in place, once, and keeps
the original beside it: `config.1x.yaml` for the global file,
`.dev-orchestra.1x.yaml` for a project's. It prints each key it changed and each
it left out, with the reason, and writes the latter at the top of the new file.
Comments are not carried over. To go back to 1.x, put the original back.

If your team commits `.dev-orchestra.yaml`, upgrade together: anyone
still on 1.x does not get the settings of the converted file.

| 1.x | 2.0 |
| --- | --- |
| `architect`, `implementer` | `roles.architect`, `roles.implementer` |
| `review_fixer` | `roles.fixer` |
| `orchestrator` | `roles.fix_checker`. The conductor is simply the session you talk to |
| `review.max_review_iterations` | `review.code.max_iterations` |
| `optimization.level` | `review.max_findings`: `aggressive` 4, `balanced` 6, `quality` 10 |
| `progress.updates`, `progress.interval_seconds` | `progress.wait_seconds` |
| `design.require_approval: true` | `gates.level: B` |
| `design.require_approval: auto` or `false` | nothing: `gates.level` is `C` unless you set it |

**Check `gates.level`.** At `C`, the default, a model may approve a small, safe
plan in your place. Set it to `B` to approve every plan yourself.

Gone, because 2.0 decides them by itself or has no such stage: a reviewer's
`when`, `high_risk_model` and `relevance`; `model_tiers`;
`optimization.auto_tier`, `low_risk_max_files`, `low_risk_max_lines`,
`skip_unneeded_roles`, `narrow_re_reviews` and `risk_judge`; the `risk_judge` and
`units_judge` blocks with their budgets and deadlines; `design.resume`;
`review.start_before_tests`; `workspace.stale_notice_days`;
`instructions.orchestrator`. `projects.dir` is gone too.

An unknown key, or a value that is not allowed, now stops `start` instead of being
passed over.

## Commands

| 1.x | 2.0 |
| --- | --- |
| `config setup`, `config reset` | `config set preset …`, or ask in the session. The wizard is gone |
| `config set KEY VALUE` | the same, with your words in `--note` |
| `config validate`, `config path` | `doctor`, `config show` |
| `config suggest-roles` | none |
| `reviewer add`, `set`, `remove`, `list` | edit `reviewers` or `reviewers_extra`; `config show` lists them |
| `model list` | none: a family follows the newest model ([Configuration](configuration.md#roles-and-reviewers)) |
| `design questions` | `questions ask`, `record`, `answer`, `show` |
| `run architect` | `design` |
| `run implementer` | `implement`; after red tests, `implement --repair` |
| running the tests, then `state record test` | `test` |
| `review snapshot`, `review run`, `review consolidate` | `review` |
| `review run --design` | `design review` |
| `review triage` | `triage`, or `triage --design` |
| `review fix-brief`, `run review_fixer` | `fix` |
| `review show`, `review status`, `summary` | `status`, and the reports under `.ai/workflows/<id>/reviews/` |
| `workflow accept`, `workflow check-accepted` | `accept`. Nothing takes the place of the check before a merge |
| `workflow list`, `use`, `remove` | none: name one with `--workflow ID` |
| `units …` | `implement` runs and joins the parts; `implement --unit NAME` runs one again |
| `tokens show`, `budget show`, `optimization report` | `report metrics` |
| `state …`, `budget consume`, `progress record` | none: each command records itself |
| `project init`, `list`, `project task …` | `project save`, `project show`, `task confirm`, `accept`, `update`, `reject` |
| `agent …` | none: `config show` lists the seats |

New: `drive` (runs the steps one after another and stops where it needs you),
`review range`, `review changes`, `release sweep`, `release check`, `cast set`,
`intervene`, `stop clear`. The exit codes changed as well; they are in
[SKILL.md](../skills/dev-orchestra/SKILL.md).

There is no way any more to run a role on a prompt of your own, or to run one
reviewer of the panel alone.

## Your records

2.0 uses the same `.ai/` directory and ignores the workflows and Projects 1.x
left in it. Read them as files, or delete them. In the configuration directory,
`verified/<provider>-resume.json` is no longer used and can go too.

## Your scripts

`--json` prints other keys than in 1.x, for every command. The environment
variables `DEV_ORCHESTRA_CONFIG`, `DEV_ORCHESTRA_HOME`, `DEV_ORCHESTRA_WORKFLOW`,
`DEV_ORCHESTRA_SESSION` and `DEV_ORCHESTRA_NO_USER_PROVIDERS` mean what they did.

## Your own adapters

- Import from `orchestra.providers.base`; it was `orchestrator.providers.base`.
- `build_command` must take the keyword `role`, and so must an overridden `run`
  or `command_line`. An overridden `_launch` takes `command_kwargs`.
- The `resume_*` members, the `resume_session` argument and `session_init` are
  gone: every run starts a new CLI session.
- It can no longer implement or fix.

`doctor` names an adapter that did not load, and why. The minimal one is in
[Your own CLI](configuration.md#your-own-cli).

## Going back

Finish what 2.0 has under way, put the two original files back in place, and
install from the [`1.x`](https://github.com/istb16/dev-orchestra/tree/1.x) branch.
