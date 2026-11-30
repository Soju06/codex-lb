## MODIFIED Requirements

### Requirement: Source-routed Responses tools are capability-filtered

On both source-routed Responses endpoints, the proxy MUST forward `function` tools unchanged and drop other tools not supported by the source model. It MUST strip references and `include` selectors for dropped tools without stripping function choices or unrelated selectors. It MUST remove empty tool-only fields. Source metadata declares capability via `supports_search_tool`, `experimental_supported_tools`, or a non-blank string `multi_agent_version` for `namespace`.

#### Scenario: Codex-only tools are dropped for a plain source model

- **GIVEN** a Responses-capable source model with no tool capability opt-ins
- **WHEN** a Responses request with a `function` tool, a `namespace` tool, and a `web_search` tool is forwarded to it
- **THEN** the forwarded payload contains only the `function` tool
- **AND** `experimental_supported_tools` in `raw_metadata_json` can explicitly opt a model in to additional tool types

#### Scenario: Search-capable source models keep web-search tools

- **GIVEN** a source model whose `raw_metadata_json` sets `"supports_search_tool": true`
- **WHEN** a Responses request with a `function` tool and a `web_search` tool is forwarded to it
- **THEN** the forwarded payload contains both tools
- **AND** a `tool_choice` of `{"type": "web_search"}` is preserved
- **AND** the `web_search_preview` alias is also preserved for search-capable models

#### Scenario: tool_choice referencing a dropped tool is removed

- **GIVEN** a source model with no tool capability opt-ins
- **WHEN** a Responses request with a `function` tool, a `web_search` tool, and `tool_choice` `{"type": "web_search"}` is forwarded to it
- **THEN** the forwarded payload contains only the `function` tool
- **AND** the forwarded payload contains no `tool_choice` key

#### Scenario: include entries of a dropped tool are pruned

- **GIVEN** a source model with no tool capability opt-ins
- **WHEN** a Responses request with a `function` tool, a `web_search` tool, and `include` `["web_search_call.action.sources", "reasoning.encrypted_content"]` is forwarded to it
- **THEN** the forwarded payload contains only the `function` tool
- **AND** the forwarded payload's `include` contains only `"reasoning.encrypted_content"`
- **AND** the same pruning applies to file-search, code-interpreter, and computer-use selectors, removing `include` entirely if no selector remains
- **AND** pruning applies to `/backend-api/codex/responses` and `/v1/responses`

#### Scenario: Dropping every tool removes the tool-only fields

- **GIVEN** a source model with no tool capability opt-ins
- **WHEN** a Responses request whose tools are all unsupported is forwarded to it
- **THEN** the forwarded payload contains no `tools`, `tool_choice`, or `parallel_tool_calls` keys

#### Scenario: Collaboration tools are forwarded to a capable HTTP source

- **GIVEN** a source model declares `multi_agent_version: "v2"`
- **WHEN** codex-lb forwards a Responses request with a `namespace` tool and a matching tool choice
- **THEN** the forwarded payload preserves the namespace tool and its tool choice
