# Eval set

Labelled units that score how well a prompt and model version record code. Each case in `cases/`
holds a unit's files and the record a correct answer contains:

| Field | Matched by |
| --- | --- |
| `endpoints` | Method and route, with path parameters compared as `{param}` |
| `outbound_calls` | Kind (`http`, `grpc`, `topic`, `table`, `procedure`) and target |
| `decisions`, `risks` | The file and a quote from the line; a claim matches when its evidence is within 3 lines |
| `capabilities` | Name; a predicted name matches when it shares at least half the label's words |

`status: proposed` means an agent drafted the labels; a person changes it to `confirmed` after
checking them. Only confirmed cases gate a prompt change (`--confirmed-only`).

```bash
valxel-recover eval                    # stub client: parser facts only, a baseline
valxel-recover eval --live             # through the LLM gateway, with VALXEL_RECOVER_MAP_MODEL
valxel-recover eval --live --confirmed-only --min-recall 0.8 --min-precision 0.8   # the gate
```

The stub baseline finds endpoints and most calls (they come from the parsers) and no decisions or
risks (only a model finds those), so its scores there are 0 by design.

Cases from owners' corrections are added with `valxel-recover feedback export-evals`.
