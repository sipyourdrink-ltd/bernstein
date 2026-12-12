## Interactive approvals preserve the reviewed tool arguments

After a queued tool call is resolved, its private resolution file retains the
tool name and full arguments. Operators can compare the arguments with the
SHA-256 digest in the matching human decision event. This applies to new
resolutions, including rejections and always-allow promotions.
