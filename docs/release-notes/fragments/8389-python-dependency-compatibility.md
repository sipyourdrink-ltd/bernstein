## Keep native telemetry working after Python dependency updates

Fresh installs exclude OpenTelemetry API 1.46.0 because it rejects the logger
arguments used by FastAPI 0.165.1. The lock uses OpenTelemetry 1.46.1.
Ruff and pytest retain the versions used for the current gate benchmark.
