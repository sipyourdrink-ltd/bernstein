## Keep the doctor environment type contract focused

The doctor regression now checks the real status implementation, its
parameter-preserving decorator, and Finding as explicit mypy inputs. It retains
a fresh cache, checks the concrete return type, and rejects an invalid env
argument while avoiding a large transitive implementation graph in this
focused unit test. Existing project-wide advisory checks and scoped typecheck
gates remain unchanged, as do the four runtime PATH cases and the 120-second
subprocess limits (#8309).
