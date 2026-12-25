## `bernstein token-report` uses the model's own price

For records without a recorded cost, `bernstein token-report` took the first price entry
whose name occurs in the model name, so `gpt-5-mini` was priced as `gpt-5`, `o4-mini` as
`o4` and `gemini-3-flash` as `gemini-3`. It now uses the most specific entry, as cost
tracking already does.
