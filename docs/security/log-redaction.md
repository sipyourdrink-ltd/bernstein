# Log redaction (PII filter)

Bernstein installs a logging filter to mask email addresses, phone numbers,
SSNs, credit-card numbers, IBANs and recognized credentials in log messages.

Source: `src/bernstein/core/observability/log_redact.py`.

## How it is installed

`install_pii_filter()` runs unconditionally as a module-level side effect
when `bernstein.core.orchestration.bootstrap` is imported:

```python
# core/orchestration/bootstrap.py
install_pii_filter()
```

There is no `bernstein.yaml` switch or environment variable to disable it -
the filter is attached on every Bernstein process startup. Calling
`install_pii_filter()` again (on the same logger) is a no-op: the function
stores the filter instance on an attribute (`_bernstein_pii_filter`) and
returns the existing one instead of double-attaching.

To protect a specific logger instead of the root logger:

```python
from bernstein.core.observability.log_redact import install_pii_filter
import logging

install_pii_filter(logging.getLogger("my_module"))
```

## What it redacts

| Pattern | Regex intent |
|---|---|
| `email` | standard `local@domain.tld` addresses |
| `phone` | US-style phone numbers, with or without a leading country code |
| `ssn` | `###-##-####` |
| `credit_card` | 16 digits, optionally grouped in 4s with spaces or dashes |

Log redaction also checks 15 to 34 uppercase ASCII letters and digits in
IBAN format, either compact or spaced in groups of four. The checksum helps
reduce false positives. It cannot verify national formats or account ownership.

The filter formats the message, then checks the original text for PII and
credentials. Overlapping detections produce a single `[REDACTED]` mask. For
example, an IBAN in an email address cannot leave the domain visible. The
filter stores the masked text in `record.msg` and clears `record.args`.

The [PII scan quality gate](pii-scan-gate.md) independently scans diffs
for the four patterns in the table. The IBAN check applies to log redaction.

## Limitations

- **Pattern coverage.** Names, addresses and other free-form personal
  information may fall outside the supported patterns.
- **Only `record.msg` / `record.args` are scrubbed.** Exception tracebacks
  attached via `exc_info=True` are rendered by the log formatter directly
  from the traceback object (`formatException`), which this filter does not
  touch. PII embedded in an exception's own message string or in a frame's
  local variables is not redacted when it is logged through `exc_info`.
- **Logging-module scoped.** Output that bypasses Python's `logging` module
  entirely - `print()`, direct stdout writes, structured audit-chain entries
  - is not covered by this filter.
- **No opt-out.** Because installation is unconditional at bootstrap import
  time, there is currently no supported way to disable the filter short of
  monkeypatching or not importing the bootstrap module.

## Related

- [PII scan quality gate](pii-scan-gate.md) - pre-merge secret/PII scanning
  of agent-produced diffs (a different mechanism, same four PII patterns).
- [Tool-output redaction](tool-output-redaction.md) - scrubs what a tool
  produced before the hook receiver persists it (a third sink, again
  independent of this filter).
