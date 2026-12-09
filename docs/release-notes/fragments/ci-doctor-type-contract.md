## Bound the doctor environment type-contract check

The focused doctor regression now type-checks the real status implementation,
its parameter-preserving decorator, and the Finding contract as explicit
inputs. It keeps a fresh mypy cache, checks the concrete return type, and still
rejects an invalid env argument. Unrelated transitive implementation imports
are left to the unchanged full-project typecheck gate, avoiding the repeated
120-second cold-check timeout observed in the Intel macOS nightly job.

The four runtime PATH cases, subprocess time limits, production code, and
workflow gates are unchanged.
