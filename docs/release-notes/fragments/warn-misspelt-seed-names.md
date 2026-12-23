## A misspelt role or adapter name in the seed file is pointed out

A run accepted a misspelt role in `team` or `role_model_policy` (`bakcend`) without a message. It now logs a warning that names the closest known role; nothing is rejected or rewritten. A misspelt adapter in `role_model_policy.<role>.cli` or in a plan step (`clude`) was reported as a program that is not installed. The error now says that the adapter is unknown and suggests the closest one, as do the refused agent start and the error for an unknown `--cli` value.
