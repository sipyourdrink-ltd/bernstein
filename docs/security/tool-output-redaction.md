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

A PEM private key becomes one `[REDACTED]` from its header to its footer when
enough base64 to be a key stands between the two. That includes what a diff, a
log or another program put between its lines. Two keys printed at the same time,
with their lines mixed, become one `[REDACTED]` from the first header to the last
footer.

Without that much, the header and the footer are treated like a header without a
footer (see below), and the text between them stays. So a page or a message that
names both around `...` or around one short example keeps its prose. Several
examples add up, and so does other base64 next to one: below the start of an
Ed25519 key, 32 characters are enough.

Enough is 100 characters of base64 (letters, digits, `+` and `/`). A key that
says in its first bytes that it is shorter than 200 characters, such as an
Ed25519 key with 64, needs half of its own length. A key in the older encrypted
format does not say its length: below its `DEK-Info` field, 64 characters are
enough. The first start of a key or field between the two sets the number, so a
message inside a short key that shows the start of a long one raises it, and
lines of the short key can then stay. A `DEK-Info` field above the first header
of its kind was only shown and does not count. Runs of 12 or more characters are
counted, except:

- runs that consist mostly of words, unless one is directly below an encryption
  field;
- hexadecimal digits of one case, such as checksums and IDs;
- digests in base64: 24 characters ending in `==`, 28 or 44 ending in `=`, and 88
  ending in `==`, unless a key starts in the run;
- what stands directly behind `sha1-`, `sha256-`, `sha384-`, `sha512-` or
  `SHA256:` (also with the other of `-` and `:`), or behind `ssh-ed25519`,
  `ssh-rsa` or `ecdsa-sha2-nistp256`, `384` or `521` and a space;
- the fixed text that every OpenSSH key starts with, or a part of it.

A key with a header and a footer of its own counts for the header around it only
when that one has data of its own outside the key or an encryption field above
it, or when the inner pair holds the starts of two keys, as when their lines are
mixed.

Other base64 still counts, such as a random identifier or a SHA-384 without a
prefix. When the start of a key or a `DEK-Info` field stands between a header and
a footer that a text names, and enough base64 with it, the prose between the two
is removed. That includes a certificate or a public key below a `DEK-Info` line
that a page shows under the header.

A message can name a footer in the middle of a key, so the key is followed to a
later footer when more of it stands above that one. What is above the `-----END`
line of a certificate or a public key is not looked at for this. One that is cut
off before that line counts like other base64. Lines of a key that another
program mixed into such a block, after a message that named the footer, can stay.

A line of a short key that consists mostly of words by chance is not counted. In
narrow lines such a key can then be handled like one without a footer. Nor is a
line of fewer than 12 characters counted: a 64-character key in the older
encrypted format, wrapped again at 12 or 15 characters, counts 60 and stays,
with its footer.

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

When the footer is missing, or less than enough of a key stands before it, the
header and the lines of the key that directly follow each other are removed.
Each of them must have the same text before it as the first one, except for
numbers and for IDs of the same length, and be as long. A word before the first
line counts as an ID when it has a digit. A shorter line of 16 or more
characters counts as the last. So below the first line, lines of fewer
characters stay, and so does all below a line of other text. When the footer or
the whole block of another key stands between the lines, as when two are printed
at the same time, the search goes on directly below it. A header without a
footer that stands on its own line like the header of a block, inside the block
or directly before it, is taken for the header of another key printed at the
same time, also when no line follows it. Then the lines directly below the
footer of the block that are shaped like those of its key are removed too; what
stands below other text there stays. When the last line shown is a full one, a
single word of 16 or more letters and digits directly below it that is no longer
goes with the key, but a checksum of 32 or more digits stays. A header that no
key follows is replaced alone.

A search or a preview can show only the ends of a key file. So with a footer, the
one line of base64 directly above it goes too, when it has 16 or more characters,
is no longer than the first line, has the same text before it, only spaces behind
it and does not consist mostly of words (80% or more). Further lines above that one
stay.

Below the fields of an encrypted key, such as `DEK-Info`, the first line stays
when it consists mostly of words and no other line of the key directly follows
it. Data there of up to 44 characters that ends in `=` is taken for a digest and
stays too. So an encrypted key on a 112-bit curve without its public part, which
has 44, stays, with its footer too. The header of a certificate or of another PEM
block ends the search for that first line.

A key is recognised by its first line. When that line is missing, or shows fewer
than 12 characters of the key, only the header is replaced, with a footer or
without. That is so for a key in such short lines, and for output that was wrapped
again so that the first line of the key breaks near its start. A key in the older
encrypted format is found by its `DEK-Info` field as well: with a footer, enough of
the key in any lines below the field removes all up to the footer; without one,
the first line below the fields must have 16 or more characters.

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
