# reference_join — enrich a row from a keyed reference table

A row arrives carrying a business key and nothing else about it:

```csv
order_id,product,quantity
A-1001,hats,3
```

The description, price, category and tax treatment of `hats` live somewhere
else. `reference_join` matches the row's key against a reference table and
lifts named values onto the row.

## Run it

```bash
elspeth run --settings examples/reference_join/settings.yaml --execute
elspeth run --settings examples/reference_join/settings_nested.yaml --execute
elspeth run --settings examples/reference_join/settings_missing_product.yaml --execute   # exits 1 BY DESIGN
elspeth run --settings examples/reference_join/settings_multi.yaml --execute             # exits 1 BY DESIGN
elspeth run --settings examples/reference_join/settings_chained.yaml --execute           # exits 1 BY DESIGN
```

| Config | Table | Rows | Ends |
|---|---|---|---|
| `settings.yaml` | `products.csv` (flat) | 5 | COMPLETED, exit 0 |
| `settings_nested.yaml` | `products.json` (nested, one sparse entry) | 5 | COMPLETED, exit 0 |
| `settings_missing_product.yaml` | `products.csv` (flat) | 3 | **PARTIAL, exit 1 by design** |
| `settings_multi.yaml` | `products.csv`, `regions.csv`, `tax_rates.csv` | 5 | **PARTIAL, exit 1 by design**: 4 enriched, 1 original row quarantined |
| `settings_chained.yaml` | `product_aliases.csv`, `products.csv`, `fulfilment.csv` | 4 | **PARTIAL, exit 1 by design**: 3 enriched, 1 original row quarantined |

## Multiple CSV lookups, independent defaults, atomic quarantine

`settings_multi.yaml` performs three lookups inside one `reference_join`:

| Input key | CSV / reference key | Output | Miss policy |
|---|---|---|---|
| `product` | `products.csv` / `sku` | `product_description`, `unit_price` | Defaults `Unlisted product`, `0.00` |
| `region_code` | `regions.csv` / `code` | `region` | Default `Unmapped region` |
| `tax_code` | `tax_rates.csv` / `code` | `tax_rate` | Fail the whole row |

In this variant each lookup reads its key from the original arriving row.
CSV values and the configured defaults here are strings; this variant
deliberately does not coerce numeric text.

The deterministic fixture has these outcomes:

| Order | Product result | Region result | Tax result | Destination |
|---|---|---|---|---|
| M-1001 | Matched hats | Metropolitan | 0.10 | `output/multi_enriched.csv` |
| M-1002 | Product defaults | Metropolitan | 0.10 | Enriched |
| M-1003 | Matched socks | Region default | 0.00 | Enriched |
| M-1004 | Matched gloves | Region default | Missing `unknown` | `output/multi_quarantine.csv` |
| M-1005 | Product defaults | Region default | 0.10 | Enriched |

M-1004 demonstrates atomicity: although the first lookup matches and the second
has a configured default, the third fails. Its quarantine row contains exactly
the five original columns (`order_id`, `product`, `region_code`, `tax_code`,
`quantity`), with no partial enrichment or default columns. Landscape attributes
the error to lookup index 2, table `taxes`, reason `reference_miss`. The successful
rows record per-lookup match/default attribution. The audit database is
`runs/multi_audit.db`; the four successful rows plus one quarantined row make the
run PARTIAL and the CLI exit 1.

## Resolve one shared key, then reuse it across tables

`settings_chained.yaml` runs these lookups in configuration order:

| Input key | CSV / search column | Returned expression → output field | Miss policy |
|---|---|---|---|
| `product_alias` | `product_aliases.csv` / `alias` | `ref['sku']` → `product_code` | Default string `socks` |
| `product_code` from lookup 0 | `products.csv` / `sku` | `ref['description']` → `product_description`; `ref['unit_price']` → `unit_price` | Fail |
| `product_code` from lookup 0 | `fulfilment.csv` / `sku` | `ref['warehouse']` → `warehouse` | Fail |

C-1001 resolves `sunhat` to `hats`, then obtains the product and warehouse.
C-1002 has an unknown alias: its configured default `socks` is a normal lookup
key in both later tables. C-1004 resolves `raincoat` to `coats`. C-1003 resolves
`driving-gloves` to `gloves` and finds its product, but has no fulfilment entry:
the entire original order goes to `output/chained_quarantine.csv`, with exactly
`order_id`, `product_alias`, and `quantity`. No intermediate key, description,
or price is emitted. Landscape records lookup index 2 and table `fulfilment`.

Self and forward references are rejected at configuration load, as are
duplicate output names. Outputs cannot overwrite arriving fields. Schema and
required-input admission happen before lookup evaluation; for admitted rows,
the first failing lookup stops processing. Closed source schemas reject
unavailable external keys at validation; an observed source checks their
presence for each row at execution.

`on_miss: "null"` produces a null output, but null is an invalid key if a later
lookup consumes it. That consumer fails with `invalid_input`, even with its
own null/default policy. A configured default string is looked up normally;
if the string is absent from the next table, that lookup uses its own miss
policy. A null output that is not used as a key can remain in a successful row.

## The three things worth understanding

### 1. The table is configuration, not a second source

`reference_file` is read by the settings loader, not by the transform. The
table's bytes land inside the node's options, which means they land inside the
node identity and the run's topology hash.

That is the whole design. Edit `products.csv` between a run and its resume and
the resume is **refused**, because the enrichment answers would differ from the
ones already recorded. A transform that opened a file at row time would have
neither that protection nor the one sources get (resume never re-reads a
source; rows replay from the content-addressed payload store).

The consequence you will notice first: `reference_file` resolves relative to
**this directory**, not the repository root, and is confined to it. That is why
`products.csv` sits beside `settings.yaml` while `orders.csv` is addressed as
`examples/reference_join/orders.csv` in the source block. Sources and reference
tables genuinely do not resolve paths the same way.

### 2. Two names, two sides of the join

```yaml
key_field: product            # the column on the ARRIVING ROW
reference_key_name: sku       # the key column INSIDE the reference table
```

Values are addressed by expression over the matched entry, bound as `ref`:

```yaml
output:
  product_description: "ref['description']"          # flat CSV
  tax_rate: "ref['tax']['rate']"                     # nested JSON
```

This is the engine's existing expression grammar. There is deliberately no
second, shorter spelling for the flat case — one grammar, so a reader never has
to work out which of two forms they are looking at.

### 3. A miss fails the row by default

`on_miss` covers two situations with one policy: the row's key is absent from
the table, or an output path does not resolve inside the entry that *did*
match. It applies per output field.

* `fail` (default) — the row becomes an error, routed by `on_error`.
* `null` — that one field is null; siblings that resolved are kept.
* `default` — that one field takes its `default_values` entry.

`settings_missing_product.yaml` shows why `fail` is the default. Order A-2002
asks for `scarves`, which the table does not list, and the run ends PARTIAL with
that row in `output/unknown_products.csv`. The alternative — emitting the order
with blank enrichment columns — puts a row in the output that no downstream
reader can tell apart from a correctly enriched one.

`settings_nested.yaml` shows the granularity. `products.json` gives `socks` no
`tax` member, so `tax_rate` takes its default while that row keeps the
description and price the table *could* supply.

## What this is not

Not a way to read a data file at runtime, and not a second source. The table is
fixed when the run starts.

If you want the reference data to become **rows** — one token per record,
traversing the DAG and landing in the audit trail — that is `blob_fetch` plus
`blob_csv_expand`, and it is the right shape for ingesting a dataset. It is the
wrong shape for a lookup table, and you would then need a join to get the values
back onto the main line, which is this transform.

## Files

| File | Role |
|---|---|
| `orders.csv` | Main line: 5 orders, every product listed |
| `orders_with_unknown.csv` | Main line: 3 orders, one product absent from the table |
| `products.csv` | Flat reference table |
| `products.json` | Nested reference table; `socks` deliberately lacks `tax` |
| `orders_multi.csv` | Five orders exercising three independent CSV lookups |
| `regions.csv`, `tax_rates.csv` | Additional configuration tables for the multi-lookup variant |
| `orders_chained.csv` | Four orders exercising shared-key chaining and original-row quarantine |
| `product_aliases.csv`, `fulfilment.csv` | Alias-to-product key and product-to-warehouse tables |
| `output/` | Written by the runs |
| `runs/` | Landscape audit databases, one per config |
