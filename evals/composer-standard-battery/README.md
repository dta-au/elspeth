# Composer operator acceptance cases

Use the [live acceptance runner](../../scripts/composer_acceptance/README.md) for automated end-to-end checks. Its `05_complaint_sla` case supplies six complaints, checks each classification and joined SLA against expected rows, and verifies execution evidence.

Use the [manual turns](battery.md) for these additional authoring checks. Send all turns for a case in the same session, execute the resulting pipeline, and inspect the output.

| Case | Additional behaviour to check |
| --- | --- |
| `complaint_triage` | The Composer invents the source rows and creates a lookup table from the operator's instructions. |
| `manufacturing_leads` | A third turn adds a reference join downstream of the existing LLM node and preserves the first two turns' work. |
| `vendor_risk` | A supplied prompt interpolates the fields of a wide input row and produces four separate typed or textual outputs. |

The [colour-persona regression](colour-persona-disclosure.md) adds checks on the visible explanation, the saved prompts and graph, and output after a branch failure.

The manual prompts were transcribed from operator use on 2026-09-02. The earlier vendor-risk reference screenshot, `vendor-risk-run-complete.png`, is available in Git history.
