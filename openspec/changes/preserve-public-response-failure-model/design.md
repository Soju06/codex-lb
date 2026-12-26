## Design

Pass the model already associated with the request into the common public stream normalizer from both dispatch paths. Capture a non-empty model on any original upstream response envelope before normalization; it is authoritative for a later synthetic failure. Supply the known model only when shaping a failure envelope that lacks one; never replace a non-empty upstream model or invent usage. Leave native-only streams and unparseable source data passthrough unchanged. This repairs error serialization, not the cause of a disconnect, and deliberately does not add retry behavior.
