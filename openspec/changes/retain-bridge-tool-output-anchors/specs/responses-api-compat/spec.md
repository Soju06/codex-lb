## ADDED Requirements

### Requirement: HTTP bridge preserves tool-output continuation anchors

The bridge MUST classify non-empty input made entirely of pending tool
outputs as a continuation. A raw string and its normalized single user
message MUST use the same 4,096-character full-resend threshold.

#### Scenario: Pending outputs rely on the anchored tool calls

- **WHEN** one or more input items are all pending tool outputs
- **THEN** the bridge MUST preserve the existing response-anchor requirements

#### Scenario: Normalization preserves the text threshold

- **WHEN** text is supplied directly or as the equivalent single user message
- **THEN** the bridge MUST classify 4,095 characters as a continuation and
  4,096 characters as a possible full resend

#### Scenario: Multi-item conversation retains its classification

- **WHEN** the input contains multiple items including something other than a
  pending tool output
- **THEN** the bridge MUST retain the existing possible-full-resend
  classification and apply its normal replay checks
