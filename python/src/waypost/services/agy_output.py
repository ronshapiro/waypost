"""agy JSON output model and the WhatsApp token report. Port of `AgyOutput` and
`formatAgyTokenReport` in `handler.go`. P6 builds the runner on top of this."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class AgyUsage:
  input_tokens: int = 0
  output_tokens: int = 0
  thinking_tokens: int = 0
  cache_read_tokens: int = 0
  total_tokens: int = 0


@dataclass(frozen=True)
class AgyOutput:
  conversation_id: str = ""
  status: str = ""
  response: str = ""
  duration_seconds: float = 0.0
  num_turns: int = 0
  usage: AgyUsage = AgyUsage()
  model: str = ""


DEFAULT_TASK_NAME = "Antigravity"
MINIMUM_COST_FOR_ESTIMATE = 0.002


@dataclass(frozen=True)
class ModelPricing:
  label: str
  input_price_per_million: float
  cache_read_price_per_million: float
  output_price_per_million: float


# Gemini Flash list prices, dollars per million tokens.
FLASH_PRICING = ModelPricing(
  label="Flash",
  input_price_per_million=0.075,
  cache_read_price_per_million=0.01875,
  output_price_per_million=0.30,
)

# Gemini Hydrogen list prices (2x Flash), dollars per million tokens.
HYDROGEN_PRICING = ModelPricing(
  label="Hydrogen",
  input_price_per_million=0.15,
  cache_read_price_per_million=0.0375,
  output_price_per_million=0.60,
)


def get_model_pricing(model_name: str) -> ModelPricing:
  normalized_model_name = model_name.strip().lower()
  if "hydrogen" in normalized_model_name:
    return HYDROGEN_PRICING
  return FLASH_PRICING


def format_token_report(
  task_name: str,
  group_name: str,
  output: Any | None,
  run_error: str | None,
  model_name: str = "",
) -> str:
  normalized_task = task_name.strip()
  normalized_group = group_name.strip()
  if normalized_task.lower() == DEFAULT_TASK_NAME.lower():
    normalized_task = ""

  header_parts: list[str] = []
  if normalized_group:
    header_parts.append(normalized_group)
  if normalized_task:
    header_parts.append(normalized_task)

  if header_parts:
    lines = [f"🤖 [{' || '.join(header_parts)}]"]
  else:
    lines = ["🤖 [AGY Token Report]"]

  succeeded = run_error is None and (
    output is None or output.status == "" or output.status.upper() == "SUCCESS"
  )
  if not succeeded:
    if run_error is not None:
      status = f"FAILED ({run_error})"
    elif output is not None and output.status:
      status = output.status
    else:
      status = "FAILED"
    lines.append(f"Status: {status}")

  if output is not None:
    usage = output.usage
    if usage.total_tokens > 0:
      output_details = str(usage.output_tokens)
      if usage.thinking_tokens > 0:
        output_details = f"{usage.output_tokens} (thinking: {usage.thinking_tokens})"
      token_summary = f"input: {usage.input_tokens} || output: {output_details}"
      if output.num_turns > 1:
        token_summary += f" || total turns: {output.num_turns}"
      lines.append(token_summary)
      effective_model_name = model_name.strip() or getattr(output, "model", "").strip()
      pricing = get_model_pricing(effective_model_name)
      cost = (
        usage.input_tokens * pricing.input_price_per_million
        + usage.cache_read_tokens * pricing.cache_read_price_per_million
        + usage.output_tokens * pricing.output_price_per_million
      ) / 1_000_000.0
      if cost > MINIMUM_COST_FOR_ESTIMATE:
        lines.append(f"{pricing.label} cost estimate: ${cost:.4f}")
    if output.conversation_id:
      lines.append(f"Conversation: {output.conversation_id}")

  return "\n".join(lines).strip()
