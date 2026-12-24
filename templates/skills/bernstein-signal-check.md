---
name: bernstein-signal-check
description: Check for orchestrator signals during work
whenToUse: Periodically while working, approximately every 60 seconds, or before starting a long-running operation
---

Check for orchestrator signals:

```bash
cat {{WAKEUP_FILE}} 2>/dev/null
cat {{SHUTDOWN_FILE}} 2>/dev/null
```

An empty or missing file means no signal.

If **SHUTDOWN** has content: commit any in-progress work and exit immediately:

```bash
git add -A && git commit -m "[WIP] work in progress" 2>/dev/null || true
exit 0
```

If **WAKEUP** has content: read its contents, address the concern described, then continue your work.
