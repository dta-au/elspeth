# Template Files and Lookups Example

This example demonstrates ELSPETH's support for external template files and YAML-based lookup tables with two-dimensional lookups.

## Features Demonstrated

1. **External Template File** (`template_file`) - Load Jinja2 templates from separate files
2. **External Lookup File** (`lookup_file`) - Load YAML data for use in templates
3. **Two-Dimensional Lookups** - Use `lookup.X[row.Y]` to map row values to lookup data
4. **Audit Metadata** - Template and lookup sources are tracked in Landscape for traceability

## Use Case: Customer Support Ticket Classification

The example classifies customer support tickets using an LLM. Each ticket has:
- `ticket_id`: Unique identifier
- `category_id`: References a category in the lookup table
- `priority_id`: References priority handling instructions
- `subject`: Ticket subject line
- `body`: Ticket content

The lookup table maps IDs to:
- Full category names with descriptions
- Priority-specific handling instructions

## File Structure

```
template_lookups/
├── README.md
├── settings.yaml           # Sequential pipeline configuration
├── input.csv               # Sample support tickets
├── prompts/
│   ├── classify.j2         # External Jinja2 template
│   └── categories.yaml     # Lookup data (categories, priorities)
├── output/
│   ├── results.json        # JSON Lines results
│   └── quarantine.json     # Rows routed on error
└── runs/
    └── audit.db            # Sequential mode audit trail
```

## How Two-Dimensional Lookups Work

In the template, you can access lookup data using row values as keys:

```jinja2
{# lookup.categories is a dict, row.category_id selects the entry #}
Category: {{ lookup.categories[row.category_id].name }}

{# lookup.priorities maps priority_id to handling instructions #}
Instructions: {{ lookup.priorities[row.priority_id].instructions }}
```

This pattern is powerful for:
- Mapping codes to full descriptions
- Selecting prompt variations based on input data
- Building dynamic prompts without hardcoding values

## Audit Trail

The output adds `classification`, `classification_usage` and `classification_model`. Landscape records the following audit metadata:
- `classification_template_source`: Path to template file
- `classification_template_hash`: SHA-256 of template content
- `classification_lookup_source`: Path to lookup file
- `classification_lookup_hash`: SHA-256 of canonical JSON lookup data

This ensures every classification can be traced back to the exact template and lookup data used.

## Running the Example

```bash
set +x
umask 077
: "${OPENROUTER_API_KEY:?export the API key from your secret store}"
# Generate a key only for a fresh example. Reuse it for related runs.
if [[ -z ${ELSPETH_FINGERPRINT_KEY:-} ]]; then
  ELSPETH_FINGERPRINT_KEY=$(openssl rand -hex 32)
fi
export ELSPETH_FINGERPRINT_KEY

# Run sequential mode
uv run elspeth run -s examples/template_lookups/settings.yaml --execute --verbose

# Check results
cat examples/template_lookups/output/results.json

# Check landscape database
sqlite3 examples/template_lookups/runs/audit.db "SELECT run_id, status FROM runs;"
```
