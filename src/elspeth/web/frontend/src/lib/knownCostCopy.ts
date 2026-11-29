/** All user-visible known-cost wording is kept here, in one place. */
import type {
  KnownCostBasis,
  KnownCostCertainty,
  KnownCostNote,
  KnownCostUnpricedReason,
  KnownPricedRowCost,
  KnownRowCost,
} from "@/types/index";

// The maximum-figure warning. Its wording may change; this string is the
// only place it lives.
const HIGHEST_FIXED_WARNING =
  "This counts only the fixed text in the longest version of this prompt. Your row data is extra, so a row can cost more, and the total grows with every row.";

export const KNOWN_COST_COPY = {
  // Each map is total over its wire union, so a new value without wording
  // fails the typecheck.
  chips: {
    exact: "Exact prompt text",
    fixed_text: "Fixed input, estimated count",
    plus_row_data: "Plus your data",
    highest_fixed: "Highest fixed part",
    rough: "Rough, at least",
  } satisfies Record<KnownCostCertainty, string>,
  explanations: {
    exact: "We know the exact text this step sends for every row, and no row data is inserted. The figure prices this prompt text for one row at the listed price. The model's reply is billed separately.",
    fixed_text: "We know the exact text this step sends for every row, and no row data is inserted. The count uses a similar tokenizer, not this model's own, so the real count can differ.",
    plus_row_data: "We know how many tokens the fixed part of the prompt uses. Your row data is added to it. We cannot know how big your data will be, so the figure does not include it.",
    highest_fixed: HIGHEST_FIXED_WARNING,
    rough: "We only have a rough idea of the tokens. The prompt changes with your row data, or sends images, so this counts only the part that is always sent.",
  } satisfies Record<KnownCostCertainty, string>,
  basis: {
    static_text_model_encoding: "Counted from the prompt's fixed text with the model's own tokenizer.",
    static_text_proxy_encoding: "Counted from the prompt's fixed text with a similar tokenizer, not the model's own.",
  } satisfies Record<KnownCostBasis, string>,
  // Which configured field was priced (the price source is the litellm list
  // whenever a field was priced).
  pricedField: {
    model_setting: "Priced from the litellm model price list for this step's model setting (input rate only; uncached).",
    pricing_model_override: "Priced from the litellm model price list for this step's pricing_model override (input rate only; uncached).",
  } satisfies Record<KnownPricedRowCost["priced_field"], string>,
  // Why an unpriced figure has no price. Only the model-setting case names
  // the pricing_model remedy; an override that is already set is not listed.
  unpriced: {
    model_not_listed: "No price is listed for this model. An operator can set pricing_model on this step to name the model it is priced as.",
    override_not_listed: "The pricing model named on this step is not in the price list, so no price is shown.",
    price_not_looked_up: "This model's price is not looked up, because the price library would contact the provider or sign in to find it. An operator can set pricing_model on this step to name the model it is priced as.",
    override_price_not_looked_up: "The price of the pricing model named on this step is not looked up, because the price library would contact the provider or sign in to find it.",
  } satisfies Record<KnownCostUnpricedReason, string>,
  caveats: {
    row_data_substituted: "Row data is added to this prompt and is not counted.",
    variable_text_not_counted: "Parts of the prompt that change between rows are not counted.",
    images_sent: "Images are sent and are not counted.",
    lookup_values_not_counted: "Lookup values are not counted.",
    schema_parameter_not_counted: "The response schema sent with each request is not counted.",
    quantity_approximate: "Token counts are estimates.",
  } satisfies Record<KnownCostNote, string>,
  note: "any additional data you send is on top of this",
  tokenizer: "Token counts are approximate and can be higher or lower than the model's own count. Real usage is usually higher.",
  reply: "Replies are billed on top and are not included.",
  noPrice: "no price available for this model",
  noCostData: "No cost data for this step",
  // A listed price that could not be read or applied. The wording of this
  // state is an open question; this string is the only place it lives.
  priceUnavailable: "Price unavailable",
  inputTokensPerRow: "input tokens / row",
  inputCostPerRow: "/ row (input, uncached)",
  floorPrefix: "At least ",
} as const;

/** The hover and focus text for a known cost: what it is, how it was counted, its price source and caveats. */
export function knownCostDetail(cost: KnownRowCost): string {
  return [
    KNOWN_COST_COPY.explanations[cost.certainty],
    KNOWN_COST_COPY.tokenizer,
    KNOWN_COST_COPY.basis[cost.basis],
    cost.priced ? KNOWN_COST_COPY.pricedField[cost.priced_field] : KNOWN_COST_COPY.unpriced[cost.unpriced_reason],
    ...cost.caveats.map((caveat) => KNOWN_COST_COPY.caveats[caveat]),
  ].join(" ");
}

export function knownCostFigure(cost: KnownRowCost): string {
  // Only a floor is labelled "At least": a rough count, a fixed part with row
  // data of unknown size added on top, and a fixed prompt sent with a
  // response schema that is billed as input but not counted. A highest fixed
  // part never is, since a shorter branch can cost less.
  const floor =
    cost.certainty === "rough" ||
    cost.certainty === "plus_row_data" ||
    (cost.certainty !== "highest_fixed" && cost.caveats.includes("schema_parameter_not_counted"));
  const prefix = floor ? KNOWN_COST_COPY.floorPrefix : "";
  const tokens = `~${cost.per_row_quantity.toLocaleString()} ${KNOWN_COST_COPY.inputTokensPerRow}`;
  if (!cost.priced) {
    return `${prefix}${tokens} · ${KNOWN_COST_COPY.noPrice}`;
  }
  const dollars = cost.per_row_cost_usd === 0 ? "$0" : `$${cost.per_row_cost_usd.toPrecision(3)}`;
  return `${prefix}${tokens} · ${dollars} ${KNOWN_COST_COPY.inputCostPerRow}`;
}
