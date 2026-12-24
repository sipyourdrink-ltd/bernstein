# Signal Check Instructions

Every 60 seconds while working, check for your `WAKEUP` and `SHUTDOWN` signal
files. Run the `cat` commands given in your own instructions: they name your
session's files, which are under the run's checkout and not necessarily under
your working directory. An empty or missing file means no signal.

## If SHUTDOWN has content

Save work and exit immediately:

```bash
git add -A && git commit -m "[WIP] {TASK_TITLE}" 2>/dev/null || true
exit 0
```

## If WAKEUP has content

Read the file, address the concern (save progress, report status), then continue working.

## Writing heartbeats

Every 30 seconds, write a heartbeat so the orchestrator knows you are alive:

```bash
cat > .sdd/runtime/heartbeats/{SESSION_ID}.json <<EOF
{"timestamp": $(date +%s), "files_changed": {FILES_CHANGED}, "status": "working", "current_file": "{CURRENT_FILE}"}
EOF
```
