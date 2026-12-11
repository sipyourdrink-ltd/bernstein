## Request size limits, local caches and scalar verification

The task server enforces the body size limit while reading a request. The
runtime ignores legacy cache and predictor entries, so the first run after
an upgrade can rebuild local data. Scalar property checks use the supported
expression subset documented in the CLI verification guide.
