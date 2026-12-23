## A misspelt role or adapter name in the seed file is pointed out

A run accepted a misspelt role in `team`, `role_model_policy` or a team manifest (`bakcend`) without a message. It now logs a warning that names the closest known role; nothing is rejected or rewritten. A misspelt adapter in `role_model_policy.<role>.cli` or in a plan step (`clude`) was reported as a program that is not installed. The error now also asks about the adapter with the closest name, as do the refused agent start and the error for an unknown `--cli` value.
