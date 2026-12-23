# Tool-output redaction (post-tool enforcement)

Bernstein inspects what a tool **produced** before that text reaches disk. The
check runs in the hook receiver's `PostToolUse` branch — the one place in the
live path where post-tool data is persisted — so the session sidecar, the
heartbeat and every downstream consumer see redacted text only.

Source: `src/bernstein/core/security/post_tool_enforcement.py`, wired from
`src/bernstein/core/server/hooks_receiver.py`.

## TL;DR

| | |
|---|---|
| Runs on | every `POST /hooks/{session_id}` whose event is `PostToolUse` |
| Reads | `tool_input` (or `input`) and `tool_response` / `tool_output` / `output` |
| Redacts | detected secrets in both, **before** truncation and before any write |
| Writes | an audit record to `.sdd/metrics/tool_audit.jsonl` |
| Blocks | a dangerous pattern writes `TOOL_ABORT` to the session's signals dir |

## What it looks for

Two independent pattern sets, both in `post_tool_enforcement.py`:

**Redacted** (replaced with the literal `[REDACTED]`, execution continues):
AWS access keys, GitHub tokens, Anthropic (`sk-ant-`) and OpenAI project
(`sk-proj-`) keys, PEM private keys, generic
`password`/`secret`/`api_key`/`access_token` assignments, SSNs, credit-card
numbers.

A PEM private key becomes one `[REDACTED]` from its header to its footer. That
includes what a diff, a log or another program put between its lines. Two keys
printed at the same time, with their lines mixed, become one `[REDACTED]` from
the first header to the last footer. When a message next to a key names such a
header or footer, ordinary lines between the two can go with the key.

A certificate, a certificate request, a revocation list, a public key or the
parameters of a curve below a header that a message names stay. So does a PKCS #7
bundle of them, if the first 108 characters of each certificate and list in it
directly follow each other. When the output ends there, or a changed line of a
diff or a line of another program stands between them, the line where the
certificate or list starts can look like a key and go. When a message below the
bundle names the footer of a private key too, all from the header to that footer
goes then. The same holds for a certificate or a list without the name of an
issuer.

The fixed text that every OpenSSH key starts with, or a part of it, stays when
what follows it in a key is nowhere below: the rest of that text and the name of
a cipher. With 12 characters of it shown, the name is not looked at. More of the
start of a key than that fixed text counts as a key.

So an OpenSSH key whose first line shows no more than that fixed text stays, with
its footer too, when what follows is not found. That is so in lines of up to 24
characters when the second line is missing, or when another message or a colour
code breaks it near its start; when the first line was cut behind the fixed text;
and for a cipher that OpenSSH never had. The compaction gate then allows such a
key below a plain header, and hides or refuses it below a labelled one.

When the footer is missing, the header and the lines of the key that directly
follow each other are removed. Each of them must have the same text before it
as the first one, except for numbers and for IDs of the same length, and be as
long. A word before the first line counts as an ID when it has a digit. A
shorter line of 16 or more characters counts as the last. So below the first
line, lines of fewer characters stay, and so does all below a line of other text.
When the last line shown is a full one, a single word of 16 or more letters and
digits directly below it that is no longer goes with the key, but a checksum of 32
or more digits stays. A header that no key follows is replaced alone.

A text can also show the fields of an encrypted key, such as `DEK-Info`, between
a header and a footer that it names. It stays when no data stands below the
fields, other than a key with a header of its own. As data count 12 or more
characters of base64 (letters, digits, `+` and `/`) with a digit, a small and a
capital letter, unless most of them are in words. Each part of a file path or a URL
between other characters, such as `.`, `-` or `?`, is read alone. So a random part
of it looks like data, as do a checksum in base64 and a random identifier. Then all
from the header to the next footer below the data goes. Without a footer, a first
line that consists mostly of words stays when no other line of the key directly
follows it.

A key is recognised by its first line. When that line is missing, or shows fewer
than 12 characters of the key, only the header is replaced, with a footer or
without. That is so for a key in such short lines, and for output that was wrapped
again so that the first line of the key breaks near its start. A key in the older
encrypted format is found by its `DEK-Info` field as well: with a footer, data in
any line below the field is enough; without one, the first line below the fields
must have 16 or more characters.

**Blocking** (execution is refused): output that looks like credential
exfiltration — `curl`/`wget`/`scp`/`rsync` aimed at a paste or tunnelling host.

## Where the output comes from

The hook adapter forwards the runner's body verbatim, so which key carries the
tool output is the runner's choice, not a Bernstein protocol. The receiver reads
the first of `tool_response`, `tool_output`, `output` that is present, and
serialises a structured value rather than dropping it — a secret in a nested
field must still be visible to the patterns. A runner that reports no output at
all does not disable enforcement: the tool input is still redacted and the audit
record is still written.

## What an operator sees

- `.sdd/runtime/hooks/{session_id}.jsonl` — the sidecar record, with
  `tool_input` and `tool_output` already redacted and then truncated to 200
  characters each. Redaction runs over the whole text first, so a secret
  straddling the cut cannot leave its first half behind.
- `.sdd/metrics/tool_audit.jsonl` — one line per `PostToolUse`, carrying the
  session, the tool, raw and redacted lengths, the count of secret patterns
  matched, and the `dangerous` / `blocked` flags. It records *that* a secret was
  found, never the secret.
- `.sdd/runtime/signals/{session_id}/TOOL_ABORT` — written through the same
  abort chain that owns every other per-tool refusal. The agent polls this file
  and can retry or skip; the session is not stopped.
- The hook response body reports `{"action": "tool_use_blocked"}` instead of
  `"tool_use_logged"` when the output was refused.

## Limitations

- **Regex-only, output-shaped.** The patterns are those of the pre-tool
  `check_secrets` flow applied to output text; a secret in a shape none of them
  match is not touched.
- **Scoped to the hook path.** Tool output that never reaches
  `POST /hooks/{session_id}` — a runner with no `PostToolUse` hook installed —
  is not covered by this mechanism.
- **Redaction, not prevention.** The tool has already run by the time the hook
  fires. The guarantee is about what is persisted and displayed, not about
  whether the secret was read.

## Related

- [Log redaction (PII filter)](log-redaction.md) — scrubs Python log records at
  the logging layer; a different sink, an overlapping pattern set.
- [PII scan quality gate](pii-scan-gate.md) — scans agent-produced diffs before
  merge. The pre-tool half of the same concern.
