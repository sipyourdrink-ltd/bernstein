## The mutation gate reaches both journal verifiers

The weekly journal check now samples 120 code changes across the file.
Its previous sample ended before either verifier. The focused tests also
check the read limit and file identity when a run resumes. The required
kill rate stays at 70% (#8353).
