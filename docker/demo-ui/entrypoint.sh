#!/bin/sh
# Public live demo: a real `bernstein run --idle` on the mock adapter, served
# read-only. demo_supervisor.py builds a throwaway project in tmpfs, seeds the
# sections a mock run cannot fill (approvals, cost history, a mission, fleet),
# starts the run, keeps a task queued, and exits after a few hours so the
# container restart policy brings up a fresh board.
#
# No provider key is read and no model is called: --idle forces the mock
# adapter for every spawn. Anonymous writes get 405 (BERNSTEIN_READONLY=1);
# only the in-container orchestrator holds the writer token.
set -eu
cd /workspace
exec python /opt/bernstein-demo/demo_supervisor.py
