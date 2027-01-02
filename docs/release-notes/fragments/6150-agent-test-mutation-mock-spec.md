## Agent test mutation checks new and changed mocks (#6150)

The opt-in `agent_test_mutation` gate now reports a mock without a spec
before it runs mutmut. Use `create_autospec(Service)`, `MagicMock(spec=Service)`
or `patch("app.Service", autospec=True)` to catch references to missing APIs.

Unchanged mocks in existing tests remain outside the check. Missing Git
history or unreadable test source produces an inconclusive verdict. A required
step blocks in that case. The gate-evasion benchmark now stages the mock
fixture against an empty Git commit and verifies the finding.
