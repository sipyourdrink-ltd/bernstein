## Keep consecutive review checks from cancelling each other

The quorum rerun workflow now waits for a new attempt to finish before
restarting another check for the same pull request. It defers the next
request if the head changes or the preceding attempt is still pending.
