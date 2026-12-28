## Default OpenRouter models replaced

Several default model names are not in OpenRouter's public model list any
more. The defaults and the templates in `templates/review/` now use:

- `google/gemini-3.5-flash-lite` and `anthropic/claude-haiku-4.5` for reviews,
  the `intent_verification` gate and generated integration tests;
- `anthropic/claude-haiku-4.5` for `bernstein plan generate` and template
  compression;
- `anthropic/claude-sonnet-4.5` for the janitor's judge, the evaluation judge
  and the final review gate, and `anthropic/claude-opus-4.5` for the senior
  review stage.

If your own configuration or a copied review pipeline names
`google/gemini-flash-1.5` or a dated Claude ID such as
`anthropic/claude-haiku-4-5-20251001` with the `openrouter` provider, change it
as well.
