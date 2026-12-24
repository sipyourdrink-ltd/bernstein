## Cost estimates use the price of the configured Gemini variant

Cost estimates priced `gemini-3-flash` and `gemini-3.1-pro` at the higher
`gemini-3` rate. The startup estimate, the plan review and the backlog budget
forecast now use each variant's own rate, so their figures for these models
drop. When roles use different models, the startup estimate also compares them
at these rates to find the most expensive one. Startup and plan estimates for
the `gemini` CLI adapter remain $0, and models without a listed price are
handled as before.
