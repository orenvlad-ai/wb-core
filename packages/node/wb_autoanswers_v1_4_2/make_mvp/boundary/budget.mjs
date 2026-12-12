import {PRICING} from "../scripts/constants.mjs";
import {calculateJobCost} from "../scripts/cost_accounting.mjs";

export function validStandardUsage(body) {
  const usage = body?.usage;
  if (!usage || (body.service_tier != null && body.service_tier !== "default")) return false;
  const {input_tokens: input, output_tokens: output, total_tokens: total} = usage;
  const cached = usage.input_tokens_details?.cached_tokens ?? 0;
  const write = usage.input_tokens_details?.cache_write_tokens ?? 0;
  const reasoning = usage.output_tokens_details?.reasoning_tokens ?? 0;
  return [input, output, cached, write, reasoning].every(n => Number.isSafeInteger(n) && n >= 0)
    && input > 0 && input <= 272000 && total === input + output
    && cached + write <= input && reasoning <= output;
}

// Use the input-byte ceiling only for ordinary text calls, leaving room for
// schema/message framing. Ask Responses to count images and near-limit inputs.
export async function boundedPayload(payload, trace, reservation, countInput) {
  const spent = calculateJobCost(trace, PRICING).estimated_cost_usd;
  const remaining = Math.floor((reservation - spent) * PRICING.unit_tokens);
  const {cache_write_input_tokens: inputRate, output_tokens: outputRate} = PRICING.rates;
  const images = Array.isArray(payload.input)
    && payload.input.some(message => message.content?.some(item => item.type === "input_image"));
  let input = images ? Infinity : Buffer.byteLength(JSON.stringify(payload)) + 4096;
  if (input * inputRate + payload.max_output_tokens * outputRate > remaining) {
    const counted = await countInput();
    if (!Number.isSafeInteger(counted) || counted <= 0) throw new Error("Invalid provider input count");
    input = counted + 1024;
  }
  const limit = Math.min(payload.max_output_tokens, Math.floor((remaining - input * inputRate) / outputRate));
  if (input > 272000 || !Number.isFinite(limit) || limit < 1024) {
    throw Object.assign(new Error("Role exceeds review budget or short context"), {code: "ROLE_BUDGET_EXCEEDED"});
  }
  return {...payload, max_output_tokens: limit};
}
