# Live model rules

The current local OpenCode CLI is the authority for which `opencode-go/*` models can actually be selected.

Do not trust an old static list over:
- `LIVE_MODEL_IDS.txt`
- `LIVE_MODELS_VERBOSE.txt`
- `LIVE_MODELS.md`

Never invent a model ID.

Never invent an effort/reasoning variant. Only use a variant when current local metadata proves that exact model supports that exact variant through the current provider route.

If a preferred role model is missing:
1. choose the next cheapest live model with appropriate coding/reasoning/vision capability;
2. record the substitution in the run report;
3. keep reviewer family independence for high-risk work where practical.
