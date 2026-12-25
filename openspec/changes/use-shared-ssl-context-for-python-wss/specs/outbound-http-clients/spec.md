## MODIFIED Requirements

### Requirement: Python WSS connections reuse system verification context

The Python `websockets` fallback for upstream `wss://` connections MUST reuse the shared outbound SSL verification context (`ssl.create_default_context()` augmented with `certifi` roots, matching aiohttp connectors) across separate connections and outbound-client refreshes within one initialized application lifecycle. The context MUST preserve system/environment trust (`SSL_CERT_FILE` / `SSL_CERT_DIR`), `certifi` CA roots, certificate validation, and hostname checking. Initialization MUST make the context available before ordinary request handshakes, and full outbound-client close followed by initialization MUST rebuild it from the then-current trust inputs. Plain `ws://` connections MUST receive no server-TLS context. Existing proxy resolution, native/routed transport selection and handshake cancellation cleanup MUST remain unchanged.

#### Scenario: Separate secure connections reuse the verification context
- **WHEN** multiple Python WSS connections open during one lifecycle, including after shared HTTP-client refresh
- **THEN** they use the same shared verification context without rebuilding its trust store per handshake
- **AND** close followed by reinitialization uses a newly constructed verification context

#### Scenario: Trust and hostname validation remain effective
- **WHEN** the Python WSS fallback connects to a server trusted by either the configured system/default roots or the bundled `certifi` roots with a matching hostname
- **THEN** the TLS handshake succeeds
- **AND** an untrusted chain or mismatched hostname is rejected without disabling verification

#### Scenario: Plain WebSocket and cancellation behavior are preserved
- **WHEN** the Python fallback opens a `ws://` connection or its handshake is cancelled
- **THEN** a plain connection is not given an SSL context
- **AND** cancellation preserves the existing transport cleanup and propagation behavior
