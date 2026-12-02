## ADDED Requirements

### Requirement: GPT-6.2 Astra and Sol have bundled usage prices

API-key usage, request-log, reservation, and aggregate costs MUST use the bundled rates below when no catalog entry takes precedence. `fast` and `priority` MUST use Fast rates, and `flex` MUST use Standard rates. When input exceeds 272,000 tokens, long-context rates MUST apply to the whole request. Otherwise short-context rates MUST apply. Versioned and snapshot aliases MUST use the canonical entry when no exact price exists.

#### Scenario: Bundled rate matrix

- **GIVEN** no catalog entry takes precedence
- **WHEN** a usage calculation prices GPT-6.2 Astra or Sol
- **THEN** it uses the applicable input / cached input / output rate in USD per million tokens

| Model | Standard short | Standard long | Fast short | Fast long |
| --- | --- | --- | --- | --- |
| `gpt-6.2-astra` | 8 / 0.40 / 40 | 16 / 0.80 / 60 | 16 / 0.80 / 80 | 32 / 1.60 / 120 |
| `gpt-6.2-sol` | 2 / 0.10 / 10 | 4 / 0.20 / 15 | 4 / 0.20 / 20 | 8 / 0.40 / 30 |

#### Scenario: A dated Astra snapshot uses Fast long-context rates

- **GIVEN** the bundled fallback is active
- **WHEN** `gpt-6.2-astra-2026-11-21` is requested with `fast`, 272,001 input tokens including 100,000 cached tokens, and 100,000 output tokens
- **THEN** its token cost is `$17.664032`
