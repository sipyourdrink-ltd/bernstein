## A misspelt role or adapter name is reported when the seed file loads

A misspelt role in `team` or `role_model_policy` (`bakcend`) was accepted without a message, so the policy written for that role never applied. A misspelt adapter in `role_model_policy.<role>.cli` (`clude`) was reported only when the role's agent was refused at start. Loading the seed file now warns about both and suggests the closest known name; nothing is rejected or rewritten. The error for an unknown `--cli` value suggests an adapter when one is close.
