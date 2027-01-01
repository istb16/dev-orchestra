# Codex CLI fixtures

Output of real `codex exec` runs (codex-cli 0.156.1, Windows 11, a throwaway
git repository), copied from live probes and redacted.
The originals stay out of the repository: they carry machine-specific values.
The thread ids are kept; they belonged to throwaway conversations.

| File | Run |
| --- | --- |
| `exec-json-ready.jsonl` | stdout of a fresh plan run: `codex exec --skip-git-repo-check --color never -C <ws> -s read-only --json -o <file>`, asked to reply `READY`. Verbatim. |
| `fork-help.txt` | `codex exec fork --help`. Verbatim. |
| `exec-json-tools.jsonl` | **Synthetic, not a recording.** Written from the event shapes of a `codex exec -s read-only --json` run (codex-cli 0.156.1, Windows) that ran a command and read a file. The commands keep the form the CLI printed, wrapped in `"<pwsh.exe>" -Command '...'` and `-NoProfile -Command '...'`; ids, texts, output and usage numbers are invented. It keeps the event `type`, the item `id`, `type`, `text`, `command`, `aggregated_output`, `exit_code` and `status`, and every `turn.completed` usage key. |
| `exec-json-file-change.jsonl` | **Synthetic, not a recording.** Written from the event shapes of a `codex exec -s workspace-write --json` run (same CLI) that created a file. Same fields as above, plus the `file_change` item's `changes[].path` (an absolute path, invented under `/sandbox/probe214`) and `changes[].kind`. |

## Redaction

Kept: the fields the adapter reads. Numbers, ids and the answer text are
verbatim.

If the adapter starts reading a field dropped here, copy it again from a new
recording rather than inventing it.
