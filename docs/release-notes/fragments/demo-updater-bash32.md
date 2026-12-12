## Demo updates on Bash 3.2

The demo updater can now find a passing CI check on Bash 3.2 when no
GitHub token is configured. Previously it could leave the demo on its
previous build even after a newer commit passed CI (#8336).
