## Tool-call approvals from another process reach the waiting call

A tool call waiting for approval did not see a decision made by another
process, such as `bernstein approve-tool`. It was refused when the wait ended,
and the timeout replaced the operator's decision and added a contradictory
audit record. The waiting call now picks up such a decision, and the first
published decision stands. A resolution file that is damaged or describes a
different call is never treated as an approval.
