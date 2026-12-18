## Keep dependency updates compatible with native telemetry and measured checks

Refresh the compatible runtime and documentation dependencies while excluding
OpenTelemetry API 1.46.0, which is incompatible with FastAPI 0.165.1 native
logging. Fresh installations retain the compatible lower bound and can use
OpenTelemetry 1.46.1. Ruff and pytest stay at the versions used by the committed
gate benchmark. Their upgrades need a separate benchmark and policy review
(#8354).
