## Consistent cost estimates for model variants

Budget tracking, cache-savings reporting and pre-spawn estimates now use the same most-specific matching model rate as the runner. Missing or null cache tiers use the ordinary input rate, while an explicit zero rate remains zero. Existing tariff rows, budget thresholds and unknown-model fallback policies are unchanged.
