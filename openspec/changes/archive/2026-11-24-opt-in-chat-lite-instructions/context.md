## DSH opt-in

Use the stock DSH pi-ai provider header configuration on the CLB provider only. Keep the Chat Completions API and existing provider/model identifiers. This is a provider fragment; merge it into the existing `clb` entry rather than replacing the entry.

```yaml
clb:
  headers:
    X-Codex-LB-Chat-Instructions: preserve-serial
```

DSH does not normally set `parallel_tool_calls`. The header allows serial tool calls only when the gateway selects Lite. A standard fallback leaves the field absent; explicit `parallel_tool_calls: true` takes priority over the header and keeps the request on the standard path. This does not control parallel operations within a locally executed `run_code` call.

Load the gateway update before configuring the opt-in. To revert the opt-in, remove only this header from the CLB provider. No DSH bundle patch or session migration is needed.
