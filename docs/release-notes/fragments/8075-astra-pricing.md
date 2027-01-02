## Estimate GPT-6.2 Astra usage

Bernstein now estimates `gpt-6.2-astra` usage at OpenAI's Standard rates
for up to 272,000 input tokens per request (#8075). The tracker applies
cache rates when it receives separate counts, assuming 30-minute writes.
The agent runner prices aggregate input and output. Actual charges can
differ for cached input, longer contexts, other retention periods or
other service tiers.
