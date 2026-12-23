## A misspelt role or adapter name in the seed file is reported when a run starts

A run accepted a misspelt role in `team` or `role_model_policy` (`bakcend`), or a misspelt adapter in `role_model_policy.<role>.cli` (`clude`), without a message. It now logs a warning that names the closest known name; nothing is rejected or rewritten. The error for an unknown `--cli` value suggests an adapter when one is close.
