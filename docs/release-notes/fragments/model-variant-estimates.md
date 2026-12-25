## Cost estimates use the price of the configured Gemini variant

Cost estimates priced `gemini-3-flash` and `gemini-3.1-pro` at the higher
`gemini-3` rate. The startup estimate, the plan review and the backlog budget
forecast now use each variant's own rate, so their figures for these models
drop. When roles use different models, the startup estimate also compares them
at these rates to find the most expensive one. Startup and plan estimates for
the `gemini` CLI adapter remain $0, and models without a listed price are
handled as before.

The listed prices of the two models were too low and now match Google's
standard paid tier: $2 and $12 per million input and output tokens for
`gemini-3.1-pro`, $0.50 and $3 for `gemini-3-flash`. Costs that Bernstein
computes from tokens for these models rise accordingly, so a budget is reached
sooner. The higher price of `gemini-3.1-pro` for prompts above 200,000 tokens is
not applied.

Limits can act differently for these two models. `--budget-cap` can admit a run
that it refused before, and the confirmation for runs above $10 can stay away.
Where cost history exists, the estimate made before an agent starts rises, so a
`cost_policy` cap can hold back an agent that it admitted before.
