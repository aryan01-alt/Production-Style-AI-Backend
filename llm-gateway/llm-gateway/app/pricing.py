# USD per 1 million tokens: (input, output).
# EXAMPLE VALUES. Check each provider's pricing page and update this table.
# Free-tier usage still shows an "estimated" cost, which is what you'd pay on a paid plan.
PRICING: dict[str, tuple[float, float]] = {
    "gemini-3.5-flash-lite": (0.10, 0.40),
    "gemini-3.8-flash": (0.30, 2.50),
    "llama-3.3-70b-versatile": (0.59, 0.79),
}


def estimate_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    in_rate, out_rate = PRICING.get(model, (0.0, 0.0))
    return (input_tokens * in_rate + output_tokens * out_rate) / 1_000_000
