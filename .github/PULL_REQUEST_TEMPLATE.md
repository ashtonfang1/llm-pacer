## What this changes

<!-- One or two sentences. Describe the failure mode before the fix. -->

## Why it is needed

<!-- The CLI, provider or protocol case this addresses. -->

## How it was checked

- [ ] `python3 -m unittest discover -s tests -v` passes
- [ ] `python3 -m llm_pacer demo` passes
- [ ] New behaviour has a test that fails without this change
- [ ] No model fallbacks, no payload rewriting, no new runtime dependencies

## Notes for reviewers

<!-- Anything non-obvious: ordering guarantees, timer behaviour, protocol quirks. -->
