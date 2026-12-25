## Claude Code hooks are signed correctly on macOS

The hook command signs each event with `openssl` and expected a label in front
of the digest. The LibreSSL that ships with macOS can print the digest alone.
The signature was then empty and the task server rejected the event. The
command now reads both formats.
