# Changelog

## [1.25.0](https://github.com/Soju06/codex-lb/compare/v1.24.0...v1.25.0) (2026-12-12)


### ⚠ BREAKING CHANGES

* **auth:** dashboard 403 denials on permission-gated routes now return code permission_required with param=<permission>. Admin-only reads (conversations, conversation archive, audit log) no longer return admin_access_required, and the re-gated mutations (account credential exports, firewall rules, guest password, upstream-proxy endpoint creation) return permission_required instead of read_only_access to a guest. The read/write session permissions and built-in admin/guest behavior are otherwise unchanged.
* **config:** Set retention in Settings → Advanced → Data retention if you used CODEX_LB_REQUEST_LOG_RETENTION_DAYS or CODEX_LB_USAGE_HISTORY_RETENTION_DAYS. An unset window disables that retention job. CODEX_LB_HTTP_DOWNSTREAM_TRANSPORT_POLICY, CODEX_LB_OPENAI_CACHE_AFFINITY_MAX_AGE_SECONDS and CODEX_LB_WARMUP_MODEL no longer seed dashboard settings. Remove CODEX_LB_HTTP_RESPONSES_SESSION_BRIDGE_GATEWAY_SAFE_MODE. Leave CODEX_LB_WORKERS_PER_INSTANCE unset or set it to 1.
* **settings:** CODEX_LB_UPSTREAM_STREAM_TRANSPORT is removed (startup WARN if still set). Operators who pinned it to http/websocket must pin the transport in Settings -> Routing -> Upstream stream transport after upgrade.

### Features

* **accounts:** filter by plan and remember sorting ([#2751](https://github.com/Soju06/codex-lb/issues/2751)) ([b1c4782](https://github.com/Soju06/codex-lb/commit/b1c478249c42ba6254f19a50fefedf8a199b02c9))
* **accounts:** redeem all eligible reset credits in one action ([#2725](https://github.com/Soju06/codex-lb/issues/2725)) ([e1576e9](https://github.com/Soju06/codex-lb/commit/e1576e9f81b0f12aadc953b0c283766c5c407e3a))
* **accounts:** sort by status and remaining quota ([#2578](https://github.com/Soju06/codex-lb/issues/2578)) ([72630bb](https://github.com/Soju06/codex-lb/commit/72630bbfeee9e3b0d9acfb95e2b1e706b8b0188e))
* **accounts:** support multi-file auth imports ([#2564](https://github.com/Soju06/codex-lb/issues/2564)) ([a6ebfa6](https://github.com/Soju06/codex-lb/commit/a6ebfa6aeb06f64b9a301cc6d0562229351cba8d))
* **archive:** re-encode closed conversation archive hours as zstd ([#2599](https://github.com/Soju06/codex-lb/issues/2599)) ([027eef3](https://github.com/Soju06/codex-lb/commit/027eef37a6e6ffb2e1503f397f0af03a8f3ec965))
* **audit:** record the acting account, target and severity on audit rows ([#2225](https://github.com/Soju06/codex-lb/issues/2225)) ([8e57607](https://github.com/Soju06/codex-lb/commit/8e5760726a34332d869aac682a3932170621966b))
* **auth:** add an OIDC identity provider with UI-configured, encrypted connection settings ([#2411](https://github.com/Soju06/codex-lb/issues/2411)) ([837964b](https://github.com/Soju06/codex-lb/commit/837964b914c73058ba0e3bb0a10fd6c6403f9a18))
* **auth:** add dashboard role rows with code-defined preset grants ([#2217](https://github.com/Soju06/codex-lb/issues/2217)) ([08f9634](https://github.com/Soju06/codex-lb/commit/08f9634e9fb2f1fbc48932c3c522a59b88588e76))
* **auth:** add dashboard user tables and migrate the shared admin into a user ([#2218](https://github.com/Soju06/codex-lb/issues/2218)) ([195b33b](https://github.com/Soju06/codex-lb/commit/195b33b8cc9fdb10b91eb2f045daa1e58fbdc6ff))
* **auth:** add resource-scoped dashboard permission vocabulary ([#2196](https://github.com/Soju06/codex-lb/issues/2196)) ([9559603](https://github.com/Soju06/codex-lb/commit/95596039434e855f36520fbc9477552b7aa960f9))
* **auth:** connect company sign-in from Organisation settings ([#2417](https://github.com/Soju06/codex-lb/issues/2417)) ([ca243de](https://github.com/Soju06/codex-lb/commit/ca243dec437d82c407ff2da8f64b61e0a0189e43))
* **auth:** enable the operator and viewer presets end to end, require TOTP for admin-level accounts ([#2328](https://github.com/Soju06/codex-lb/issues/2328)) ([aa75e1c](https://github.com/Soju06/codex-lb/commit/aa75e1c12aa802b6364c68aafd3da194b3c3cf01))
* **auth:** gate local password sign-in behind a policy and protect break-glass access ([#2385](https://github.com/Soju06/codex-lb/issues/2385)) ([1330855](https://github.com/Soju06/codex-lb/commit/1330855ec6988ab3eb72c0ee3c3d41cbce02324c))
* **auth:** honor optional proxy API keys ([#2781](https://github.com/Soju06/codex-lb/issues/2781)) ([cdbdf0d](https://github.com/Soju06/codex-lb/commit/cdbdf0dfa183fb571ece9510f9db48e966231a00))
* **auth:** make dashboard users the source of truth for login and sessions ([#2223](https://github.com/Soju06/codex-lb/issues/2223)) ([9cfce7f](https://github.com/Soju06/codex-lb/commit/9cfce7f21bbad6595acf688be2864f3e466ee5c0))
* **auth:** map identity-provider groups to roles and add the organisation settings group ([#2358](https://github.com/Soju06/codex-lb/issues/2358)) ([4096c18](https://github.com/Soju06/codex-lb/commit/4096c18acffcfca9267258057678e3898744db85))
* **auth:** provision and deprovision accounts over SCIM 2.0 ([#2431](https://github.com/Soju06/codex-lb/issues/2431)) ([1d4ad21](https://github.com/Soju06/codex-lb/commit/1d4ad21f716d5b4b959a826dd7ade6abec08f198))
* **auth:** re-verify a credential before sensitive dashboard changes ([#2334](https://github.com/Soju06/codex-lb/issues/2334)) ([c9d5443](https://github.com/Soju06/codex-lb/commit/c9d5443ca07874fb3de5bd3ee88f355d033464a1))
* **auth:** reject cross-site dashboard mutations and start the client least-privilege ([#2204](https://github.com/Soju06/codex-lb/issues/2204)) ([e040053](https://github.com/Soju06/codex-lb/commit/e040053b0b9ec07dd46805660c18e6ffa1bc6876))
* **auth:** resolve trusted-header identities to accounts through sign-in providers ([#2331](https://github.com/Soju06/codex-lb/issues/2331)) ([94fb4d0](https://github.com/Soju06/codex-lb/commit/94fb4d0a33b7681bc1276b9b013150bd2bd33974))
* **auth:** restrict guest-visible sensitive surfaces and make guest sessions revocable ([#2201](https://github.com/Soju06/codex-lb/issues/2201)) ([d6a7ca6](https://github.com/Soju06/codex-lb/commit/d6a7ca662860e2b427e462f434319273bcd240bd))
* **cli:** add --log-level and --log-file; stop the metrics server resetting logging ([#2507](https://github.com/Soju06/codex-lb/issues/2507)) ([1a976b6](https://github.com/Soju06/codex-lb/commit/1a976b67de989b6ffc6520d5aa6e2e06311a8169))
* **cli:** add targeted session metadata preview and repair ([#2323](https://github.com/Soju06/codex-lb/issues/2323)) ([b3ba73d](https://github.com/Soju06/codex-lb/commit/b3ba73d0775c3fd0757503d246849a1c3f1eae09))
* **cli:** bound whole-home retag planning and report progress ([#2325](https://github.com/Soju06/codex-lb/issues/2325)) ([a9b952a](https://github.com/Soju06/codex-lb/commit/a9b952a5237c6eda62d839a0a053b6b710ac49b3))
* **dashboard:** add a cross-account prompt cache isolation probe ([#2372](https://github.com/Soju06/codex-lb/issues/2372)) ([8256755](https://github.com/Soju06/codex-lb/commit/82567556f9f75ea13986667fc5282f035b7ca8d2))
* **dashboard:** add request heatmap on dashboard ([#2146](https://github.com/Soju06/codex-lb/issues/2146)) ([8004f98](https://github.com/Soju06/codex-lb/commit/8004f988faf9ec6be4cea842a3390efabef613fa))
* **dashboard:** hide restricted surfaces from read-only guests ([#2203](https://github.com/Soju06/codex-lb/issues/2203)) ([478e960](https://github.com/Soju06/codex-lb/commit/478e96035c044f1dd2cff1d2398f16daa49190c1))
* **dashboard:** redesign weekly pace card as runway timeline ([#1798](https://github.com/Soju06/codex-lb/issues/1798)) ([0bade4e](https://github.com/Soju06/codex-lb/commit/0bade4e8127f95b3cad7c7099992efa9a756b86b))
* **dashboard:** surface subscription-overflow attribution in the request log and dashboard ([#2123](https://github.com/Soju06/codex-lb/issues/2123) WP-G) ([#2355](https://github.com/Soju06/codex-lb/issues/2355)) ([21eedbf](https://github.com/Soju06/codex-lb/commit/21eedbfda6c36ef8e9cdda94a7c73b6c0d98b540))
* **dashboard:** surface thread identity and cache locality metrics ([#2378](https://github.com/Soju06/codex-lb/issues/2378)) ([b36e5a0](https://github.com/Soju06/codex-lb/commit/b36e5a050d28074f47c777f639f03fcf2fc74472))
* **dashboard:** weekly runway model + per-key burn attribution ([#1797](https://github.com/Soju06/codex-lb/issues/1797)) ([ebd2e5f](https://github.com/Soju06/codex-lb/commit/ebd2e5fce5331e669fb383468f35367b92bce615))
* **db:** add chunk transcript reader ([#1930](https://github.com/Soju06/codex-lb/issues/1930)) ([57d9088](https://github.com/Soju06/codex-lb/commit/57d90888033ec038a86cdef7ca52a2a560e1b2f0))
* **db:** add subscription-overflow schema (model_source_pins, dashboard_settings columns) ([#2165](https://github.com/Soju06/codex-lb/issues/2165)) ([c1da68b](https://github.com/Soju06/codex-lb/commit/c1da68b167dab64a4160019066d86fbc1349ca56))
* **db:** explain guarded migration recovery stamping ([#2322](https://github.com/Soju06/codex-lb/issues/2322)) ([c17305b](https://github.com/Soju06/codex-lb/commit/c17305b75948ea25d6466dec09279f465faeb973))
* **db:** log per-revision migration progress ([#2307](https://github.com/Soju06/codex-lb/issues/2307)) ([0d0802b](https://github.com/Soju06/codex-lb/commit/0d0802b767e76d16d1fd78689d62c52515428528))
* **frontend:** fold the auth cards into one Access card that grows with the team ([#2251](https://github.com/Soju06/codex-lb/issues/2251)) ([53253c1](https://github.com/Soju06/codex-lb/commit/53253c11621c26646f2c95acae2b958fcb5f0432))
* **frontend:** show provenance and reset-to-inherited on data retention settings ([#2231](https://github.com/Soju06/codex-lb/issues/2231)) ([8aecad8](https://github.com/Soju06/codex-lb/commit/8aecad868aa21ea72b727ecc7c995f08e0a85d61))
* **frontend:** tier the login form and header by account facts, add the invite route ([#2237](https://github.com/Soju06/codex-lb/issues/2237)) ([04a309d](https://github.com/Soju06/codex-lb/commit/04a309df223674d1d90cbe622481c9ab40aceee5))
* **health:** expose request-persistence ownership during drain ([#2344](https://github.com/Soju06/codex-lb/issues/2344)) ([2948898](https://github.com/Soju06/codex-lb/commit/294889803c3c5c92a63d217c24cbb5289511269c))
* **load-balancer:** discount relatively slow accounts (first-token latency + per-model output throughput) in weighted selection ([#2258](https://github.com/Soju06/codex-lb/issues/2258)) ([dda902d](https://github.com/Soju06/codex-lb/commit/dda902de6c7ec9848dd0056532357b08628c50a5))
* **metadata:** automate pricing and Codex version updates with cost backfill ([#2298](https://github.com/Soju06/codex-lb/issues/2298)) ([2554fdd](https://github.com/Soju06/codex-lb/commit/2554fdd7a8e2a169587d335dbf807dfa307c7591))
* **model-sources:** route decisions and systemone to capable sources ([#2766](https://github.com/Soju06/codex-lb/issues/2766)) ([0c663b8](https://github.com/Soju06/codex-lb/commit/0c663b8b6d5f9bcfde64212eaa6bdcdd1d3b1d12))
* **models:** add gpt-6 astra catalog support ([#2085](https://github.com/Soju06/codex-lb/issues/2085)) ([38ce833](https://github.com/Soju06/codex-lb/commit/38ce833d78ddee07ff8b9111f638e1f04ef5327b))
* **nix:** add flake.nix ([#1948](https://github.com/Soju06/codex-lb/issues/1948)) ([fcdd635](https://github.com/Soju06/codex-lb/commit/fcdd63583086ac9cf85bdff5a998d8e23c07fa77))
* **proxy:** add native Codex traffic parity ([#1995](https://github.com/Soju06/codex-lb/issues/1995)) ([82a58af](https://github.com/Soju06/codex-lb/commit/82a58aff3a25e33903f41fb094dd29b492f80c1e))
* **proxy:** add shared/isolated thread cache identity modes (default shared). Isolated mode scopes cache identity to the selected account on HTTP Responses routes, including the HTTP session bridge. Clients connecting directly over WebSocket continue to use shared identity ([#2376](https://github.com/Soju06/codex-lb/issues/2376)) ([883c914](https://github.com/Soju06/codex-lb/commit/883c9140b0836ffc3e9eb601665f24c191e71bb0))
* **proxy:** add transcript core storage ([#2430](https://github.com/Soju06/codex-lb/issues/2430)) ([ee4bc39](https://github.com/Soju06/codex-lb/commit/ee4bc3965aedf2ef0870c232b1c5a1d1fa4e1284))
* **proxy:** allow plaintext proxy credentials and surface a dashboard warning ([#2144](https://github.com/Soju06/codex-lb/issues/2144)) ([a8339c8](https://github.com/Soju06/codex-lb/commit/a8339c8f57442b0cb2dd8a15737d6e7fb0cbdb38))
* **proxy:** decide relocation once, and rebuild a conversation from the durable spool ([#2428](https://github.com/Soju06/codex-lb/issues/2428)) ([49a363d](https://github.com/Soju06/codex-lb/commit/49a363dd6898dde6e28b748e7e202fe9f5780fd4))
* **proxy:** diversify subagents from parent accounts ([#2448](https://github.com/Soju06/codex-lb/issues/2448)) ([1e338b6](https://github.com/Soju06/codex-lb/commit/1e338b6187bd249e496d8cb99cb4d097cebd9687))
* **proxy:** enable chunk transcript writer ([#1931](https://github.com/Soju06/codex-lb/issues/1931)) ([c7916fb](https://github.com/Soju06/codex-lb/commit/c7916fb3c0a0d1ad441cd4fe40efbaf916e8550a))
* **proxy:** fall back to HTTP transport when the upstream websocket is unavailable ([#1886](https://github.com/Soju06/codex-lb/issues/1886)) ([9bc5cf8](https://github.com/Soju06/codex-lb/commit/9bc5cf82ecf1ea99cb3dae19dfacb459cb4d3675))
* **proxy:** forward explicit compact requests to model sources ([#2324](https://github.com/Soju06/codex-lb/issues/2324)) ([1687697](https://github.com/Soju06/codex-lb/commit/1687697399d890b0ebf41735e079ef95a0c735c9))
* **proxy:** let fresh requests spend usage-draining burn_first accounts ([#2790](https://github.com/Soju06/codex-lb/issues/2790)) ([fd9563c](https://github.com/Soju06/codex-lb/commit/fd9563c78eaf2800e06da377bd3995be6305aa61))
* **proxy:** persist hashed affinity decisions on request logs ([#2352](https://github.com/Soju06/codex-lb/issues/2352)) ([e32f85c](https://github.com/Soju06/codex-lb/commit/e32f85c98664bef9cc7928367b34eef087bfa9a4))
* **proxy:** subscription-exhaustion overflow to a designated model source (ship-dark) ([#2257](https://github.com/Soju06/codex-lb/issues/2257)) ([66a3e70](https://github.com/Soju06/codex-lb/commit/66a3e703465c8e9d55e83e65e8121c7768169a80))
* **proxy:** subscription-overflow core modules and hardened direct model-source routing ([#2208](https://github.com/Soju06/codex-lb/issues/2208)) ([5e6f3de](https://github.com/Soju06/codex-lb/commit/5e6f3de0461c81f0ede15d4acee7e6d41e210da9))
* **proxy:** trace terminal-frame delivery on Responses SSE streams ([#2244](https://github.com/Soju06/codex-lb/issues/2244)) ([95a9cab](https://github.com/Soju06/codex-lb/commit/95a9cab07f83809b8e955261b57e34aede8150e6))
* **routing:** add weekly subscription-first account selection ([#2750](https://github.com/Soju06/codex-lb/issues/2750)) ([4f3c652](https://github.com/Soju06/codex-lb/commit/4f3c6528693331a6f7339fd6f5c4ee6f4f0d302f))
* **settings:** conversation archive toggle in the dashboard ([#2275](https://github.com/Soju06/codex-lb/issues/2275)) ([39e5f44](https://github.com/Soju06/codex-lb/commit/39e5f44c39898c539d728a60fd9021226e63e4b1))
* **settings:** expose setting provenance and unify inheritable resolver ([#2214](https://github.com/Soju06/codex-lb/issues/2214)) ([ad4a08c](https://github.com/Soju06/codex-lb/commit/ad4a08c4873f6d272a3c8a110cdacad4c9ce35c3))
* **settings:** manage Codex session prewarm from the dashboard ([#2264](https://github.com/Soju06/codex-lb/issues/2264)) ([1205237](https://github.com/Soju06/codex-lb/commit/1205237328b5c15a4d5bf8e7f5e4d5503a1e8734))
* **settings:** manage resilience toggles from the dashboard ([#2220](https://github.com/Soju06/codex-lb/issues/2220)) ([c38e4de](https://github.com/Soju06/codex-lb/commit/c38e4de15beead64910cf074e9e457781aeb5ff7))
* **settings:** manage routing weights and overload isolation from the dashboard ([#2224](https://github.com/Soju06/codex-lb/issues/2224)) ([09b48eb](https://github.com/Soju06/codex-lb/commit/09b48eb2768e4f4a6a19ab3fabd7a0280669ad01))
* **settings:** manage stream and bridge request budgets from the dashboard ([#2279](https://github.com/Soju06/codex-lb/issues/2279)) ([efe0f58](https://github.com/Soju06/codex-lb/commit/efe0f581a18a36f4d491b92a36ef79b0c432d252))
* **settings:** manage the bridge operation spool retention from the dashboard ([#2337](https://github.com/Soju06/codex-lb/issues/2337)) ([6d11e56](https://github.com/Soju06/codex-lb/commit/6d11e560c9324a5f2ad7a0c6260780f1d2df2ea9))
* **settings:** manage upstream timeouts and request budgets from the dashboard ([#2221](https://github.com/Soju06/codex-lb/issues/2221)) ([5794d8d](https://github.com/Soju06/codex-lb/commit/5794d8d7a70e113afae4df0d83b03058831f0bbd))
* **settings:** pause background schedulers from the dashboard ([#2281](https://github.com/Soju06/codex-lb/issues/2281)) ([069b82b](https://github.com/Soju06/codex-lb/commit/069b82be3ceda8e468094f03aee0884061b2b43e))
* **settings:** per-model context window overrides in the dashboard ([#2265](https://github.com/Soju06/codex-lb/issues/2265)) ([f1ff7c7](https://github.com/Soju06/codex-lb/commit/f1ff7c7c3309a478a998bd1c66159affd7aed961))
* **settings:** subscription-overflow model source setting, preflight and drain deadline (inert) ([#2176](https://github.com/Soju06/codex-lb/issues/2176)) ([788baae](https://github.com/Soju06/codex-lb/commit/788baaed28988cdc355bbb4175f3da418e0cb6b0))
* **ui:** add compact and fullscreen dashboard account views ([#2464](https://github.com/Soju06/codex-lb/issues/2464)) ([558c275](https://github.com/Soju06/codex-lb/commit/558c27532c3e6b982b35f9bb9d47e985ae4f5435))
* **ui:** add Japanese dashboard localization ([#2118](https://github.com/Soju06/codex-lb/issues/2118)) ([2464d2d](https://github.com/Soju06/codex-lb/commit/2464d2dabd6a7a7fb6246e1a7dd0dfd1ec110246))
* **ui:** persisted dashboard refresh cadence and smooth quota percent ([#1996](https://github.com/Soju06/codex-lb/issues/1996)) ([973770d](https://github.com/Soju06/codex-lb/commit/973770d85c04c5d63c205ff5698dcf2e7c7f2c96))
* **usage:** coalesced on-demand account refresh after usage_limit_reached ([#2125](https://github.com/Soju06/codex-lb/issues/2125)) ([35ccf8e](https://github.com/Soju06/codex-lb/commit/35ccf8e9369b10e5819229ac674a3e1c5f6569ae))
* **users:** add account management, invite links and the roles read API ([#2226](https://github.com/Soju06/codex-lb/issues/2226)) ([561311d](https://github.com/Soju06/codex-lb/commit/561311ded1d3191cf1ef271d4cd8ea97f8fd17a4))


### Bug Fixes

* **accounts:** honor proxy routes in probes and quota warmup ([#2643](https://github.com/Soju06/codex-lb/issues/2643)) ([79e83ad](https://github.com/Soju06/codex-lb/commit/79e83ad29dcee0d697a174562aa5619ed9edabc3))
* **accounts:** let the deletion scheduler exit its wait promptly ([#2362](https://github.com/Soju06/codex-lb/issues/2362)) ([c62bdd8](https://github.com/Soju06/codex-lb/commit/c62bdd80fca9f7a15c142947b3ddfe1c2cc01319))
* **accounts:** normalize business prolite plan alias ([#2512](https://github.com/Soju06/codex-lb/issues/2512)) ([9649ec7](https://github.com/Soju06/codex-lb/commit/9649ec7058321b739b2508ccec85c47b5c0b1837))
* **accounts:** omit unsupported field from force probe ([#2496](https://github.com/Soju06/codex-lb/issues/2496)) ([f8ffbac](https://github.com/Soju06/codex-lb/commit/f8ffbac2099a113fba54dfd8d77774f5bca80ffa))
* **accounts:** preserve observed monthly quota across plans ([#2321](https://github.com/Soju06/codex-lb/issues/2321)) ([bdf5f98](https://github.com/Soju06/codex-lb/commit/bdf5f980505d65b977e08871dfb50889515befcd))
* **accounts:** preserve quota chart samples and account display state ([#2489](https://github.com/Soju06/codex-lb/issues/2489)) ([ec99459](https://github.com/Soju06/codex-lb/commit/ec9945999452f60d682bfc768792ffc637d290ba))
* **accounts:** probe with a valid upstream token floor ([#1963](https://github.com/Soju06/codex-lb/issues/1963)) ([2a16683](https://github.com/Soju06/codex-lb/commit/2a16683e7609445bfbd146e5f0c80f5c2d18b322))
* **accounts:** recognize the promax plan with Pro-equivalent capacity ([#2638](https://github.com/Soju06/codex-lb/issues/2638)) ([2d06b49](https://github.com/Soju06/codex-lb/commit/2d06b49ef5fbf455092244351c62bf5373dc66ce))
* **accounts:** recover a rate-limited account on any confirmed window reset ([#2405](https://github.com/Soju06/codex-lb/issues/2405)) ([3d501ac](https://github.com/Soju06/codex-lb/commit/3d501ac5eae2ec3201d3d0a98b961793db519a27)), closes [#2404](https://github.com/Soju06/codex-lb/issues/2404) [#676](https://github.com/Soju06/codex-lb/issues/676)
* **accounts:** require spendable credits for quota override ([#2119](https://github.com/Soju06/codex-lb/issues/2119)) ([da70ac5](https://github.com/Soju06/codex-lb/commit/da70ac5d573314abc1237cdea170f599734908d1))
* **accounts:** snapshot force probe state before session cleanup ([#2524](https://github.com/Soju06/codex-lb/issues/2524)) ([e4bc88f](https://github.com/Soju06/codex-lb/commit/e4bc88ffa35b02a53d576e7edda877776a75f576))
* **api-keys:** bound expired-limit sweep progress ([#2654](https://github.com/Soju06/codex-lb/issues/2654)) ([3753069](https://github.com/Soju06/codex-lb/commit/3753069c1abe2fdbc5d93354ab7e03b2d659189d))
* **api-keys:** enforce generated key format ([#1980](https://github.com/Soju06/codex-lb/issues/1980)) ([45ac3eb](https://github.com/Soju06/codex-lb/commit/45ac3ebfde4ff2a1f33d729d9f7ee81398bcc31f))
* **api-keys:** prevent caching returned secrets ([#2021](https://github.com/Soju06/codex-lb/issues/2021)) ([a07ce56](https://github.com/Soju06/codex-lb/commit/a07ce563b2fdcb8c243eccc17d1001f3a27d42a1))
* **api-keys:** serve unslashed collection routes ([#1982](https://github.com/Soju06/codex-lb/issues/1982)) ([3ea07e5](https://github.com/Soju06/codex-lb/commit/3ea07e5ea2d653b242707f48f401f81fd485c5d0))
* **api:** preserve OpenAI root error envelopes ([#2013](https://github.com/Soju06/codex-lb/issues/2013)) ([8c4f5a2](https://github.com/Soju06/codex-lb/commit/8c4f5a27a8728f764760b499e0a2ff3c80f62ea3))
* **audit:** restrict log access to admins ([#2022](https://github.com/Soju06/codex-lb/issues/2022)) ([0ca5c72](https://github.com/Soju06/codex-lb/commit/0ca5c7249e7e899876a4a5f2ba2c104f6adc9565))
* **auth:** bind trusted-header identity to raw socket peer ([#2632](https://github.com/Soju06/codex-lb/issues/2632)) ([a500c83](https://github.com/Soju06/codex-lb/commit/a500c83877f75b1bfc8f4fac2bca101824de4090))
* **auth:** keep reauth-required accounts routable ([#1877](https://github.com/Soju06/codex-lb/issues/1877)) ([1829663](https://github.com/Soju06/codex-lb/commit/182966376efed28708ec994878debf8d3a3c8920))
* **auth:** reject duplicate trusted identity fields ([#2010](https://github.com/Soju06/codex-lb/issues/2010)) ([695ecea](https://github.com/Soju06/codex-lb/commit/695eceac6a0e920d6c757feaac9b37eb4ca37aa2))
* **auth:** reject non-ASCII TOTP digits safely ([#2487](https://github.com/Soju06/codex-lb/issues/2487)) ([65fc5e3](https://github.com/Soju06/codex-lb/commit/65fc5e3c9792bf05b70136829169a2e192cf59a5))
* **auth:** require reauthentication after an upstream invalid_refresh_token error ([#1925](https://github.com/Soju06/codex-lb/issues/1925)) ([5385eaf](https://github.com/Soju06/codex-lb/commit/5385eaff69b1e52e40d91ff1e067baf595009e78))
* **auth:** retain unexpired access on refresh preflight failure ([#2120](https://github.com/Soju06/codex-lb/issues/2120)) ([4b72339](https://github.com/Soju06/codex-lb/commit/4b7233945bf3a270a912a85a71e263173db01523))
* **automations:** pin the stale-claim reclaim window to the budget captured at run start ([#2241](https://github.com/Soju06/codex-lb/issues/2241)) ([0da41b6](https://github.com/Soju06/codex-lb/commit/0da41b64e802331faae01077c89e8c8580b4bce0))
* **balancer:** admit a hard continuity owner serving its own transient backoff ([#2486](https://github.com/Soju06/codex-lb/issues/2486)) ([488cdd7](https://github.com/Soju06/codex-lb/commit/488cdd7c45a52a5aa3c99d924d1240f3a2a7d138))
* **balancer:** count bare server_error terminals toward overload backoff ([#2360](https://github.com/Soju06/codex-lb/issues/2360)) ([7f79297](https://github.com/Soju06/codex-lb/commit/7f792970d72b0c6f88bbfd48f1f5e86278997ba7))
* **balancer:** isolate sustained-overload accounts and weight selection by error rate ([#2166](https://github.com/Soju06/codex-lb/issues/2166)) ([3de4be2](https://github.com/Soju06/codex-lb/commit/3de4be2aa9221db6a7137daca4c14c5d2a1ff639))
* **balancer:** retain warm soft sticky owners through overload isolation ([#2408](https://github.com/Soju06/codex-lb/issues/2408)) ([e54d974](https://github.com/Soju06/codex-lb/commit/e54d97433eb0d71501cf7d46b81c6e13aed9f9b4))
* **balancer:** stop waiting on a hard affinity owner the caller excluded ([#2381](https://github.com/Soju06/codex-lb/issues/2381)) ([2c85399](https://github.com/Soju06/codex-lb/commit/2c8539921ca6d1eef572c45ec3e3f51e6c3ec095)), closes [#2163](https://github.com/Soju06/codex-lb/issues/2163)
* **build:** make local CI work in Nix shell ([#2148](https://github.com/Soju06/codex-lb/issues/2148)) ([c4e58b0](https://github.com/Soju06/codex-lb/commit/c4e58b02d354164754e49e575823eb7c0ab31bb7))
* **cache:** retain failed immediate invalidations ([#2545](https://github.com/Soju06/codex-lb/issues/2545)) ([fbb9751](https://github.com/Soju06/codex-lb/commit/fbb97519a22c307c91196a08d4c9260dfd6cdd0b))
* **chat:** keep the JSON instruction in input for json_object requests ([#2746](https://github.com/Soju06/codex-lb/issues/2746)) ([5915020](https://github.com/Soju06/codex-lb/commit/5915020953a3901b28ad7ec0227756f9d699f85f))
* **ci:** repair main unit/bridge semantic-conflict tests and update serde in Cargo.lock ([#2800](https://github.com/Soju06/codex-lb/issues/2800)) ([02e4269](https://github.com/Soju06/codex-lb/commit/02e426936e6ec1c06a71fd380d9deecde1805276))
* **ci:** run the backend suite on native packaging changes ([#2494](https://github.com/Soju06/codex-lb/issues/2494)) ([4183216](https://github.com/Soju06/codex-lb/commit/4183216c96a29970850494532f1e9f5c1be9d4b4))
* **ci:** unbreak main — rustls advisory, missing contributor, stale bun.nix ([#2453](https://github.com/Soju06/codex-lb/issues/2453)) ([986a9bf](https://github.com/Soju06/codex-lb/commit/986a9bf1d3fd490a23e57b21e3dfc418205b0888))
* **clients:** reuse system trust for Python WSS ([#2110](https://github.com/Soju06/codex-lb/issues/2110)) ([bb98cdf](https://github.com/Soju06/codex-lb/commit/bb98cdf4bd15d5c573b551cdfcc8f73efb75bf39))
* **compact:** fail over revoked refresh accounts ([#2080](https://github.com/Soju06/codex-lb/issues/2080)) ([b2c5ffc](https://github.com/Soju06/codex-lb/commit/b2c5ffccee84f1ebf8e6099515f5b9caf3922efd))
* **config:** reject invalid operator values ([#2023](https://github.com/Soju06/codex-lb/issues/2023)) ([3eafbc4](https://github.com/Soju06/codex-lb/commit/3eafbc4cc79d1f91f4c2bca440582aacf05ca84e))
* **dashboard-users:** take the owner row before the owned-key cascade reads it ([#2460](https://github.com/Soju06/codex-lb/issues/2460)) ([4725a10](https://github.com/Soju06/codex-lb/commit/4725a105f1c70a8d41bc53f3f67543f528f9b693))
* **dashboard:** calm the telemetry consent dialog ([#2377](https://github.com/Soju06/codex-lb/issues/2377)) ([17267a7](https://github.com/Soju06/codex-lb/commit/17267a7df7f7335e16e8e05cb48e62baad026521))
* **dashboard:** contain mobile usage donuts ([#1937](https://github.com/Soju06/codex-lb/issues/1937)) ([6c00acc](https://github.com/Soju06/codex-lb/commit/6c00acc44493626a9de8a265b5943971cfe25218))
* **dashboard:** recover failed routes ([#2018](https://github.com/Soju06/codex-lb/issues/2018)) ([628b620](https://github.com/Soju06/codex-lb/commit/628b62061c54e5ac53ee15f10f21519113491d23))
* **dashboard:** recover from overview load errors ([#2017](https://github.com/Soju06/codex-lb/issues/2017)) ([80265ff](https://github.com/Soju06/codex-lb/commit/80265ff8552d4aaface0497d4035561b3200fb01))
* **db:** avoid reclaiming completed SQLite teardown ([#2030](https://github.com/Soju06/codex-lb/issues/2030)) ([ed2b36d](https://github.com/Soju06/codex-lb/commit/ed2b36dfb19f6b202630a5805427b87a28a17a69)), closes [#2105](https://github.com/Soju06/codex-lb/issues/2105)
* **db:** clean stale SQLite sidecars during recovery ([#1906](https://github.com/Soju06/codex-lb/issues/1906)) ([1d9332a](https://github.com/Soju06/codex-lb/commit/1d9332a32c3a62abdd1edd1d65b42b5eb4b1dacb))
* **db:** converge cache-write and model-source alembic heads ([#2802](https://github.com/Soju06/codex-lb/issues/2802)) ([a61c773](https://github.com/Soju06/codex-lb/commit/a61c7736ff3ad27de6f886405e2b07c9f1246db8))
* **db:** converge the forked thread-cache and bridge-retirement heads ([#2400](https://github.com/Soju06/codex-lb/issues/2400)) ([d28b3ad](https://github.com/Soju06/codex-lb/commit/d28b3ad26a02624b28758412719f561b63811e25))
* **db:** converge the SCIM token and subscription-overflow heads ([#2461](https://github.com/Soju06/codex-lb/issues/2461)) ([09a140f](https://github.com/Soju06/codex-lb/commit/09a140fa9979a908e60acc97232367e0a08ef32c))
* **db:** finalize SQLite cursors after cancelled writes ([#2600](https://github.com/Soju06/codex-lb/issues/2600)) ([5db588b](https://github.com/Soju06/codex-lb/commit/5db588bf09085f2182815bff5a1bb63c6584ac55))
* **db:** merge overflow and transport migration heads ([#2198](https://github.com/Soju06/codex-lb/issues/2198)) ([05a669e](https://github.com/Soju06/codex-lb/commit/05a669e68c8f5a81fb95c3082a90e32568e09ba8))
* **db:** merge the pin-index and affinity alembic heads ([#2368](https://github.com/Soju06/codex-lb/issues/2368)) ([53f9687](https://github.com/Soju06/codex-lb/commit/53f9687230247c1870c43389d2a88170e362d716))
* **db:** preserve rollback after SQLite invalidation ([#2193](https://github.com/Soju06/codex-lb/issues/2193)) ([d2b2e77](https://github.com/Soju06/codex-lb/commit/d2b2e7784b0d29a3051de002eab8fac0853f3248))
* **db:** retry the startup sentinel seed on SQLite lock contention and name the lock error ([#2339](https://github.com/Soju06/codex-lb/issues/2339)) ([1f34281](https://github.com/Soju06/codex-lb/commit/1f34281d1b21107ebf6494cfb41cad5dd5d35131))
* **db:** skip SQLite scan after verified clean shutdown ([#1907](https://github.com/Soju06/codex-lb/issues/1907)) ([d357998](https://github.com/Soju06/codex-lb/commit/d35799806196763c7b7f47657dee746b6d1afdbb))
* **deploy:** forward startup migration termination signals ([#2631](https://github.com/Soju06/codex-lb/issues/2631)) ([78d8c4e](https://github.com/Soju06/codex-lb/commit/78d8c4e678f280b99add132fb60de3ae93c0ecce))
* **deps:** bump rustls to 0.23.46 for RUSTSEC-2026-0346..0349 ([#2622](https://github.com/Soju06/codex-lb/issues/2622)) ([ed48755](https://github.com/Soju06/codex-lb/commit/ed4875583a4446c8de278de5a698fcca78c63cdf))
* **deps:** require anyio&gt;=4.14 to close Lock cancelled-waiter deadlock ([#2129](https://github.com/Soju06/codex-lb/issues/2129)) ([c085177](https://github.com/Soju06/codex-lb/commit/c085177110b4b80d5aba7cdef50093efd5565b4f))
* **docker:** keep compose Postgres on 18 until a 19 upgrade path exists ([#2767](https://github.com/Soju06/codex-lb/issues/2767)) ([32e33c6](https://github.com/Soju06/codex-lb/commit/32e33c68d9eedc6c3ccc485881e59395d40b7c8a))
* **docker:** update installed Debian runtime packages ([#2407](https://github.com/Soju06/codex-lb/issues/2407)) ([2a24140](https://github.com/Soju06/codex-lb/commit/2a2414015d607a513f7c8b49afe6111bdf88f097))
* **docker:** upgrade libzstd1 in the runtime image ([#2753](https://github.com/Soju06/codex-lb/issues/2753)) ([f545e8c](https://github.com/Soju06/codex-lb/commit/f545e8c8a4ae757e439b8005276a1490018c2cea))
* **egress:** bound the native stream queue by a byte budget instead of 64 events ([#2173](https://github.com/Soju06/codex-lb/issues/2173)) ([0ebf03f](https://github.com/Soju06/codex-lb/commit/0ebf03f3e664979e82b6246ef161e1e00ecb9425))
* **egress:** enable TCP and HTTP/2 keepalive in native client pool ([#2701](https://github.com/Soju06/codex-lb/issues/2701)) ([5960c73](https://github.com/Soju06/codex-lb/commit/5960c7393f5c92d5aa5c01be61a7dc75261d1c04))
* **health:** authorize internal drain from raw socket peer ([#2633](https://github.com/Soju06/codex-lb/issues/2633)) ([5f391d5](https://github.com/Soju06/codex-lb/commit/5f391d5e8d4be9d85b28b86d423e6b2454e205cf))
* **helm:** default global backpressure off ([#1984](https://github.com/Soju06/codex-lb/issues/1984)) ([267bcab](https://github.com/Soju06/codex-lb/commit/267bcab3fab0156c63d09ea7cf4bfd87133c7ec9))
* **http-bridge:** abandon expired ambiguous operations ([#2071](https://github.com/Soju06/codex-lb/issues/2071)) ([dd28d7d](https://github.com/Soju06/codex-lb/commit/dd28d7dff94cdd4919067c1986fd9606b9bbc6b9))
* **http-bridge:** bound terminal spool writes ([#1997](https://github.com/Soju06/codex-lb/issues/1997)) ([3d90273](https://github.com/Soju06/codex-lb/commit/3d90273e993169f91a4b2ec9dec4ab337cc4af0a))
* **http-bridge:** keep accepted output-free replays on a hard sticky owner instead of excluding it ([#2150](https://github.com/Soju06/codex-lb/issues/2150)) ([ae330ba](https://github.com/Soju06/codex-lb/commit/ae330ba9edd71a93a11151b01446a025e9d5db59))
* **http-bridge:** keep replayed history images on the bridge ([#2503](https://github.com/Soju06/codex-lb/issues/2503)) ([ccd3df0](https://github.com/Soju06/codex-lb/commit/ccd3df0faf2acaebe9908fc6eaedd6aea4e90215))
* **http-bridge:** leave the terminal append running at its bound ([#2555](https://github.com/Soju06/codex-lb/issues/2555)) ([d4a8a17](https://github.com/Soju06/codex-lb/commit/d4a8a170a6233900cabb21b565e5ab41b313516f))
* **http-bridge:** parse multi-line upstream websocket frames ([#2747](https://github.com/Soju06/codex-lb/issues/2747)) ([db2cac6](https://github.com/Soju06/codex-lb/commit/db2cac6c43619f8da666416f152a8922b2b263b5))
* **http-bridge:** parse multiline websocket JSON messages ([#2530](https://github.com/Soju06/codex-lb/issues/2530)) ([8bf93b9](https://github.com/Soju06/codex-lb/commit/8bf93b927943923b0310a12b2aa0007a8fab29a9))
* **http-bridge:** re-check liveness before retiring a stale pending session ([#1973](https://github.com/Soju06/codex-lb/issues/1973)) ([68d3728](https://github.com/Soju06/codex-lb/commit/68d3728792d402f518e480df5a4bcaae0e6c7a9f))
* **http-bridge:** recover from draining owner rejection ([#2618](https://github.com/Soju06/codex-lb/issues/2618)) ([0f58994](https://github.com/Soju06/codex-lb/commit/0f58994e29ff271ecfc13a1dbcd5067fafdef1ac))
* **http-bridge:** reject unsafe forwarded headers ([#2087](https://github.com/Soju06/codex-lb/issues/2087)) ([63ac6ae](https://github.com/Soju06/codex-lb/commit/63ac6aee0438d86c89654d326d2e904b96f1b463))
* **http-bridge:** retire denied anchors without redispatch ([#1902](https://github.com/Soju06/codex-lb/issues/1902)) ([dc016c7](https://github.com/Soju06/codex-lb/commit/dc016c741dc5c85862ccd3de3f8c9f79c11f9f5e))
* **http-bridge:** reuse reservation during local recovery ([#2353](https://github.com/Soju06/codex-lb/issues/2353)) ([98d2256](https://github.com/Soju06/codex-lb/commit/98d2256d843c3946b0b9e6e0d2140fded05692c6))
* **http-bridge:** treat usage_limit_reached as a terminal in the account capacity wait ([#2124](https://github.com/Soju06/codex-lb/issues/2124)) ([80ea67f](https://github.com/Soju06/codex-lb/commit/80ea67f9adc3f00623ee719a479837dc9c871087))
* **http-bridge:** wait for aborted bridge owner before retrying admission ([#2088](https://github.com/Soju06/codex-lb/issues/2088)) ([53b6aa3](https://github.com/Soju06/codex-lb/commit/53b6aa3fc1599df8245127ed20667d97afffd87d))
* **i18n:** add missing ja redeem-all keys and fix bridge mixin CI regressions ([#2805](https://github.com/Soju06/codex-lb/issues/2805)) ([be46849](https://github.com/Soju06/codex-lb/commit/be468498f8944ce66b7dc3120c5bfa3c269536ea))
* **images:** allow GPT Image 2 transparent PNG and WebP ([#2593](https://github.com/Soju06/codex-lb/issues/2593)) ([0f05e5a](https://github.com/Soju06/codex-lb/commit/0f05e5a2569a3ec7aba9974e078f51049a2686e3))
* **images:** release API-key reservation when cancelled before first SSE frame ([#1970](https://github.com/Soju06/codex-lb/issues/1970)) ([8297d14](https://github.com/Soju06/codex-lb/commit/8297d14b477e110ece3e2034d2f8d828669bb903))
* **images:** route image requests through compatible host ([#2537](https://github.com/Soju06/codex-lb/issues/2537)) ([af9a0fd](https://github.com/Soju06/codex-lb/commit/af9a0fd52da37acaa2935e027f1ea8d99f0521c1))
* **images:** select compatible host for images and probes ([#2320](https://github.com/Soju06/codex-lb/issues/2320)) ([92c7f62](https://github.com/Soju06/codex-lb/commit/92c7f6201a8fd31d6160570f60ee59db5686dd67))
* **load-balancer:** keep soft sticky owner when it is only request-locally unavailable ([#2234](https://github.com/Soju06/codex-lb/issues/2234)) ([81b9fbd](https://github.com/Soju06/codex-lb/commit/81b9fbd58d1e5981fdee0b6fec466729b998210a))
* **logging:** bound secret patterns to the current line ([#2091](https://github.com/Soju06/codex-lb/issues/2091)) ([8d02c82](https://github.com/Soju06/codex-lb/commit/8d02c8246bd30041af79eb32b84a9909b740794e))
* **logging:** redact non-Basic authorization values to end of line ([#2550](https://github.com/Soju06/codex-lb/issues/2550)) ([75fca34](https://github.com/Soju06/codex-lb/commit/75fca349a7e3603bca900aed6df85154e95668b3))
* **logging:** redact secrets in asyncio loop exception-handler context and harden proxy username validation ([6ecbd8b](https://github.com/Soju06/codex-lb/commit/6ecbd8bd074486c36b5b9199352b75e9e561121c))
* **metrics:** aggregate latency histogram buckets ([#2020](https://github.com/Soju06/codex-lb/issues/2020)) ([23f1061](https://github.com/Soju06/codex-lb/commit/23f1061fd81b202816969366218c175da5887dc6))
* **metrics:** bound request metric path and method label cardinality ([#1967](https://github.com/Soju06/codex-lb/issues/1967)) ([fed5473](https://github.com/Soju06/codex-lb/commit/fed54730baed25bd6cbc6d0d800713859a9927e9))
* **metrics:** stop the metrics server from reconfiguring process logging ([#2529](https://github.com/Soju06/codex-lb/issues/2529)) ([fc6e6d2](https://github.com/Soju06/codex-lb/commit/fc6e6d2438c7f1380719c93cf5e4b93cd795692a))
* **middleware:** bound zstd decoded output ([#1983](https://github.com/Soju06/codex-lb/issues/1983)) ([601f172](https://github.com/Soju06/codex-lb/commit/601f172243413b64679d37194d4510a51a25ea7d))
* **model-registry:** warm the Codex client version cache on every replica and track the current release ([#2174](https://github.com/Soju06/codex-lb/issues/2174)) ([90e9870](https://github.com/Soju06/codex-lb/commit/90e987030e14f821ab7eb2dcc9e9891a2cccb5cd))
* **model-sources:** own the chat-completions source transport through the streamed response and tidy WP-C1 residuals ([#2222](https://github.com/Soju06/codex-lb/issues/2222)) ([2a09317](https://github.com/Soju06/codex-lb/commit/2a093177a46e7abf9beb0998c4e302fd3efae242))
* **model-sources:** preserve client collaboration namespace when source declares multi-agent support ([#2724](https://github.com/Soju06/codex-lb/issues/2724)) ([75e8457](https://github.com/Soju06/codex-lb/commit/75e845775e3ad61c06497169e210aa8e611d7bb6))
* **model-sources:** preserve source base instructions in catalogs ([#2525](https://github.com/Soju06/codex-lb/issues/2525)) ([d617212](https://github.com/Soju06/codex-lb/commit/d617212a28701e44131df98e6f181370f5e6337d))
* **native:** prevent false backpressure on buffered response bursts ([#2143](https://github.com/Soju06/codex-lb/issues/2143)) ([9703ef9](https://github.com/Soju06/codex-lb/commit/9703ef9b17f677cd3ba2d8dcb0ccead879c259e5))
* **oauth:** expire abandoned browser callback listeners ([#2079](https://github.com/Soju06/codex-lb/issues/2079)) ([5650037](https://github.com/Soju06/codex-lb/commit/56500375e58ca053638498ba6d438b274fc14661))
* **oauth:** fence stale dashboard poll generations ([#1985](https://github.com/Soju06/codex-lb/issues/1985)) ([32e45ff](https://github.com/Soju06/codex-lb/commit/32e45ff330846ca7c0c5cfca01ca5937dce31ff2))
* **oauth:** follow account routes during targeted reauthentication ([#2642](https://github.com/Soju06/codex-lb/issues/2642)) ([f0b5c4d](https://github.com/Soju06/codex-lb/commit/f0b5c4da34de67fb4395bf90321ca2c409c2eb05))
* **oauth:** map auth-server transport failures to OAuthError ([#2639](https://github.com/Soju06/codex-lb/issues/2639)) ([1111bcb](https://github.com/Soju06/codex-lb/commit/1111bcbbacff2b14626eed1711577dbeb5d1ab95))
* **oauth:** stop callback query secrets from reaching logs ([#2011](https://github.com/Soju06/codex-lb/issues/2011)) ([0002016](https://github.com/Soju06/codex-lb/commit/0002016ad4f27ce107da7e11fa31006d907e2801))
* **observability:** derive sticky_key_source once, from the resolved policy ([#2375](https://github.com/Soju06/codex-lb/issues/2375)) ([cc25f27](https://github.com/Soju06/codex-lb/commit/cc25f2784cf0f2ffba71bcc032206c33cdf03641))
* **observability:** record HTTP upstream phase timings ([#2112](https://github.com/Soju06/codex-lb/issues/2112)) ([d297ecb](https://github.com/Soju06/codex-lb/commit/d297ecb28edbad01b876b6a2d22a3b4f0b65ddae))
* **openspec:** repair and enforce canonical validation ([#2025](https://github.com/Soju06/codex-lb/issues/2025)) ([1c54f9a](https://github.com/Soju06/codex-lb/commit/1c54f9ae1683892fb80ac801f198af27859b3676))
* **overflow:** keep a delivered source turn anchored before the first content frame ([#2354](https://github.com/Soju06/codex-lb/issues/2354)) ([9368d49](https://github.com/Soju06/codex-lb/commit/9368d4912db206b86564b2afe9b2608f9aba45f3))
* **proxy:** add native history and notes routes with account-local ownership ([#2101](https://github.com/Soju06/codex-lb/issues/2101)) ([1eb5341](https://github.com/Soju06/codex-lb/commit/1eb53415a0f10203bc8b2c38f8a7e3b2b124b235))
* **proxy:** advertise GPT-6 max output tokens ([#2528](https://github.com/Soju06/codex-lb/issues/2528)) ([13ddf39](https://github.com/Soju06/codex-lb/commit/13ddf396272650e099576ac84304bf0902145b8d))
* **proxy:** align compact budget with responses stream ([#2317](https://github.com/Soju06/codex-lb/issues/2317)) ([6693a48](https://github.com/Soju06/codex-lb/commit/6693a48f9ed89e230657796b19c87754b10256b5))
* **proxy:** allow output.encrypted_content in Responses API ([#2749](https://github.com/Soju06/codex-lb/issues/2749)) ([b0ef342](https://github.com/Soju06/codex-lb/commit/b0ef342787275f662ea1aec144928673d3b3f2ef))
* **proxy:** allow prefix-settled replay outputs ([#2617](https://github.com/Soju06/codex-lb/issues/2617)) ([3ee1492](https://github.com/Soju06/codex-lb/commit/3ee1492a77594f2f753eca953c2793d69af4dd45))
* **proxy:** anchor unanchored HTTP threads to a stable cache key ([#2367](https://github.com/Soju06/codex-lb/issues/2367)) ([ef70105](https://github.com/Soju06/codex-lb/commit/ef701057c22212f11ae29c0765e9b40d9701bbc8))
* **proxy:** attribute refused cross-account continuity replays ([#2384](https://github.com/Soju06/codex-lb/issues/2384)) ([63314a1](https://github.com/Soju06/codex-lb/commit/63314a1b2c0894805422c2bc3c23b6e44fb35417))
* **proxy:** back off code-less upstream 429 bursts instead of passing them through ([#2240](https://github.com/Soju06/codex-lb/issues/2240)) ([2a43034](https://github.com/Soju06/codex-lb/commit/2a4303492f2c1fd209a7490cf1493c98b56ffde1)), closes [#2239](https://github.com/Soju06/codex-lb/issues/2239)
* **proxy:** bound aggregate detached retirement lock waits ([#2315](https://github.com/Soju06/codex-lb/issues/2315)) ([09b8e89](https://github.com/Soju06/codex-lb/commit/09b8e8916b0cbee17109e43e447712481bce9959))
* **proxy:** bound in-flight response.create bytes so one client cannot OOM the proxy ([#2792](https://github.com/Soju06/codex-lb/issues/2792)) ([3a0535c](https://github.com/Soju06/codex-lb/commit/3a0535c0b22e6457a50e8487536e3997be487921))
* **proxy:** bound memory used by paused bridge streams ([#1903](https://github.com/Soju06/codex-lb/issues/1903)) ([f0ce371](https://github.com/Soju06/codex-lb/commit/f0ce3719009629ba0610a2c700b480ef187173e9))
* **proxy:** bound the detached-session retire sweep's pending_lock wait ([#2139](https://github.com/Soju06/codex-lb/issues/2139)) ([58c6a28](https://github.com/Soju06/codex-lb/commit/58c6a28f24b8672830ca4bdda911fe6f191de47e))
* **proxy:** cancel uvicorn keep-alive timer on every connection_lost and lower --timeout-keep-alive default ([02b61d5](https://github.com/Soju06/codex-lb/commit/02b61d5b38e676d25c3d3923ca62a73794f2684e))
* **proxy:** classify controlled interruptions as cancelled ([#2667](https://github.com/Soju06/codex-lb/issues/2667)) ([d826219](https://github.com/Soju06/codex-lb/commit/d826219f6b3a4d705291b76a60cd501e4c47abab))
* **proxy:** classify Windows route errors 1231/1232 as host network loss ([#2457](https://github.com/Soju06/codex-lb/issues/2457)) ([b9c4f5c](https://github.com/Soju06/codex-lb/commit/b9c4f5c22c80ab59501726031b922c0946bc4ec9))
* **proxy:** contain post-terminal health write failures ([#2319](https://github.com/Soju06/codex-lb/issues/2319)) ([4608864](https://github.com/Soju06/codex-lb/commit/4608864219dabade5271572ea565c249c461ee47))
* **proxy:** count incomplete responses toward bridge retries ([#2278](https://github.com/Soju06/codex-lb/issues/2278)) ([88b0f4b](https://github.com/Soju06/codex-lb/commit/88b0f4bab00e90fe5f736e13f3870d37a11dff21))
* **proxy:** defer keyed pre-created retry health writes until settlement ([#1926](https://github.com/Soju06/codex-lb/issues/1926)) ([f9965fa](https://github.com/Soju06/codex-lb/commit/f9965fac8fafd378e658b510631f821c7db314f0))
* **proxy:** defer Live cancellation through lease release ([#1986](https://github.com/Soju06/codex-lb/issues/1986)) ([0e07823](https://github.com/Soju06/codex-lb/commit/0e0782362aeac5df74348762c18e097c15d9f641))
* **proxy:** deliver the denied-anchor refusal to native clients ([#2387](https://github.com/Soju06/codex-lb/issues/2387)) ([b04b278](https://github.com/Soju06/codex-lb/commit/b04b27816b5639e3fbb5859f58c9df0acb72545f))
* **proxy:** do not replay an unknown WebSocket anchor's delta without the anchor ([#2731](https://github.com/Soju06/codex-lb/issues/2731)) ([96c2d14](https://github.com/Soju06/codex-lb/commit/96c2d1465a15f8ebf8706091e90e4effe273305b))
* **proxy:** don't raise when a websocket client leaves before its connect failure is sent ([#2789](https://github.com/Soju06/codex-lb/issues/2789)) ([647545a](https://github.com/Soju06/codex-lb/commit/647545af93b2e38303cc776eb73f4b581ed8b147))
* **proxy:** enforce prohibited priority service tier ([#1961](https://github.com/Soju06/codex-lb/issues/1961)) ([d6fe7e8](https://github.com/Soju06/codex-lb/commit/d6fe7e8b0538c249516e27cf79d45a5db692de25))
* **proxy:** exclude deactivated workspaces and fail over safely ([#2573](https://github.com/Soju06/codex-lb/issues/2573)) ([3d8fa7b](https://github.com/Soju06/codex-lb/commit/3d8fa7ba6b8ab63cb7622a0f76c31a40147d8850))
* **proxy:** exclude previous_response_id from model-source routing ([#1859](https://github.com/Soju06/codex-lb/issues/1859)) ([09dd934](https://github.com/Soju06/codex-lb/commit/09dd93489be9bb8dd0ad47c9b5dd33975992f494))
* **proxy:** filter vendor events from public Responses streams ([#2114](https://github.com/Soju06/codex-lb/issues/2114)) ([ec34582](https://github.com/Soju06/codex-lb/commit/ec3458219b7f2c2765fd418bb68d58e241ce38ca))
* **proxy:** fork model-transition owner conflicts ([#2083](https://github.com/Soju06/codex-lb/issues/2083)) ([9db05a1](https://github.com/Soju06/codex-lb/commit/9db05a1b13b7301dd9c4f31b40e4d7b28709839e))
* **proxy:** forward canonical prompt-cache continuations ([#2036](https://github.com/Soju06/codex-lb/issues/2036)) ([aec4d7b](https://github.com/Soju06/codex-lb/commit/aec4d7b7f66128ece52c09398c546fddea260d94)), closes [#2035](https://github.com/Soju06/codex-lb/issues/2035)
* **proxy:** forward thread affinity keys to the owner in an encoded header ([#2798](https://github.com/Soju06/codex-lb/issues/2798)) ([5f585ed](https://github.com/Soju06/codex-lb/commit/5f585ede17d8f19d7ac0bf5a6820af1ea5fce2f5))
* **proxy:** handle CRLF and malformed UTF-8 in owner forwarding ([#2488](https://github.com/Soju06/codex-lb/issues/2488)) ([14c5533](https://github.com/Soju06/codex-lb/commit/14c553342721ab25899eefe505eec63235ca5a2d))
* **proxy:** honor poisoned fallback keys before bridge anchor planning ([#2628](https://github.com/Soju06/codex-lb/issues/2628)) ([218efd9](https://github.com/Soju06/codex-lb/commit/218efd9d97ef0cd5b93e36ee67650d2748729786))
* **proxy:** ignore detached durable bridge rows as continuity owner evidence ([#2063](https://github.com/Soju06/codex-lb/issues/2063)) ([7e1c1e8](https://github.com/Soju06/codex-lb/commit/7e1c1e82614aa6223737ff45461a5494c1f29256))
* **proxy:** isolate bridge heartbeat from maintenance ([#2133](https://github.com/Soju06/codex-lb/issues/2133)) ([d402ca6](https://github.com/Soju06/codex-lb/commit/d402ca6252296fc656493f5ed52f888223a28b8c))
* **proxy:** keep frameless bridge drops account neutral ([#2075](https://github.com/Soju06/codex-lb/issues/2075)) ([6049804](https://github.com/Soju06/codex-lb/commit/60498041a430420956f0fe36b6355e5872dc2f9a))
* **proxy:** keep proxy credentials out of aiohttp ConnectionKey and redact URL userinfo in rendered logs ([9c188de](https://github.com/Soju06/codex-lb/commit/9c188de2c1e9bfc3e21f810d890c1bb17fc8ce8c))
* **proxy:** keep safety policy blocks account-neutral ([#2131](https://github.com/Soju06/codex-lb/issues/2131)) ([b28d9af](https://github.com/Soju06/codex-lb/commit/b28d9afc9473baf0fab070728259c859fc49097e))
* **proxy:** keep source Responses SSE alive and normalized ([#1854](https://github.com/Soju06/codex-lb/issues/1854)) ([6d78866](https://github.com/Soju06/codex-lb/commit/6d788664ff982c87887924694c103c9bc49331fd))
* **proxy:** keep tool_search_output in public responses ([#2092](https://github.com/Soju06/codex-lb/issues/2092)) ([0e14c24](https://github.com/Soju06/codex-lb/commit/0e14c24f631fb1f82c6a0d082156f17d3e956453)), closes [#1952](https://github.com/Soju06/codex-lb/issues/1952)
* **proxy:** name the pre-response eventless timeout honestly and derive its budget from settings ([#1974](https://github.com/Soju06/codex-lb/issues/1974)) ([0d283da](https://github.com/Soju06/codex-lb/commit/0d283da22114343efd513f42644607096356f3d0))
* **proxy:** narrow the input-image upstream transport pin ([#2386](https://github.com/Soju06/codex-lb/issues/2386)) ([cb21daa](https://github.com/Soju06/codex-lb/commit/cb21daaed6a786b8d15467ad45d44e71d1ed48e9))
* **proxy:** normalize native HTTP compression ([#2012](https://github.com/Soju06/codex-lb/issues/2012)) ([dee12b9](https://github.com/Soju06/codex-lb/commit/dee12b9530b0b4f6777bd81d7e824315e0a4bea2))
* **proxy:** normalize parallel_tool_calls for Responses-Lite upstream ([#2531](https://github.com/Soju06/codex-lb/issues/2531)) ([ce8ac81](https://github.com/Soju06/codex-lb/commit/ce8ac81f396d8878f425df953c344665fb145554))
* **proxy:** normalize SDK transcription headers ([#2031](https://github.com/Soju06/codex-lb/issues/2031)) ([e9100e5](https://github.com/Soju06/codex-lb/commit/e9100e5a8f83970df7bcd9feb739e1b820c6b27a))
* **proxy:** notify Codex clients when idle upstream context is lost ([#2636](https://github.com/Soju06/codex-lb/issues/2636)) ([c8ed450](https://github.com/Soju06/codex-lb/commit/c8ed450df4458f880261cfa8dfc6326c678af34d))
* **proxy:** pin same-owner stale-anchor replay ([#1957](https://github.com/Soju06/codex-lb/issues/1957)) ([806b744](https://github.com/Soju06/codex-lb/commit/806b7442600df181e33df50138a6451b1ba1f477))
* **proxy:** prepare portable WebSocket full resends for quota replay ([#2398](https://github.com/Soju06/codex-lb/issues/2398)) ([8af8ab5](https://github.com/Soju06/codex-lb/commit/8af8ab59b5c7e0f19eee8e4ec17b45aa1c1d9bbc))
* **proxy:** preserve agent context across HTTP bridge reconnects ([#2581](https://github.com/Soju06/codex-lb/issues/2581)) ([41bce55](https://github.com/Soju06/codex-lb/commit/41bce5596369877a7257d5ee8b38a02af567fac7))
* **proxy:** preserve agent-control outputs during slimming (takeover of [#1893](https://github.com/Soju06/codex-lb/issues/1893)) ([#1940](https://github.com/Soju06/codex-lb/issues/1940)) ([4e03323](https://github.com/Soju06/codex-lb/commit/4e03323a482d75a48a90a91eec4c536629d0abe0))
* **proxy:** preserve bounded native websocket bursts ([#2709](https://github.com/Soju06/codex-lb/issues/2709)) ([b3b42e7](https://github.com/Soju06/codex-lb/commit/b3b42e785c1fdcc1f96607d4ccbc15865c537cbf))
* **proxy:** preserve exhausted sticky failover ([#2048](https://github.com/Soju06/codex-lb/issues/2048)) ([bcad7c9](https://github.com/Soju06/codex-lb/commit/bcad7c9cbea1fc12cb66cbadfb0825137cbb687e))
* **proxy:** preserve half-open probe ownership during cleanup ([#1962](https://github.com/Soju06/codex-lb/issues/1962)) ([c6af707](https://github.com/Soju06/codex-lb/commit/c6af70745d5fad9919546ecfe53fa2b1d7572ec8))
* **proxy:** preserve local quarantine evidence during completion ([#2345](https://github.com/Soju06/codex-lb/issues/2345)) ([0221969](https://github.com/Soju06/codex-lb/commit/0221969b37f25abdc68fa6c826c3f44bed51a744))
* **proxy:** preserve newer retry state during scheduled cleanup ([#2280](https://github.com/Soju06/codex-lb/issues/2280)) ([e51290f](https://github.com/Soju06/codex-lb/commit/e51290f65a5eb31ce53f670426207cf227486193))
* **proxy:** preserve quota reset evidence in retry health ([#2626](https://github.com/Soju06/codex-lb/issues/2626)) ([23fec68](https://github.com/Soju06/codex-lb/commit/23fec6832268d55c9a71e112843f93e121fb25d2))
* **proxy:** preserve recovery spool fence during local rebind ([#1956](https://github.com/Soju06/codex-lb/issues/1956)) ([48ea383](https://github.com/Soju06/codex-lb/commit/48ea3836baffdea9da965f3bb3c1ce09a929fcc6))
* **proxy:** preserve required-owner WebSocket connect errors ([#2591](https://github.com/Soju06/codex-lb/issues/2591)) ([8738694](https://github.com/Soju06/codex-lb/commit/87386949bafea0a0c81348718a2c6c22f2353743))
* **proxy:** preserve routed file failover provenance ([#2469](https://github.com/Soju06/codex-lb/issues/2469)) ([6b10052](https://github.com/Soju06/codex-lb/commit/6b10052ecb18aa0daf2a19e2244aacbae22d1e47))
* **proxy:** preserve stale-anchor error shape presence ([#1955](https://github.com/Soju06/codex-lb/issues/1955)) ([03515bf](https://github.com/Soju06/codex-lb/commit/03515bf7f5ccf4a64ba3745a33af8e27344448ad))
* **proxy:** preserve upstream quota reset metadata on terminal errors ([#2439](https://github.com/Soju06/codex-lb/issues/2439)) ([fdfafcd](https://github.com/Soju06/codex-lb/commit/fdfafcdb9fed375584fb41b94969b086d0c771c7))
* **proxy:** preserve warmup usage on cancellation ([#2016](https://github.com/Soju06/codex-lb/issues/2016)) ([9c3306d](https://github.com/Soju06/codex-lb/commit/9c3306da0f5e1d49d0722fc1addc1b1fbe0c1532))
* **proxy:** prevent exhausted accounts from reactivating ([#2078](https://github.com/Soju06/codex-lb/issues/2078)) ([3d34092](https://github.com/Soju06/codex-lb/commit/3d34092d94dcb2f6b66099459b2216b6b7368a28))
* **proxy:** prevent level-cancellation busy spins ([#1958](https://github.com/Soju06/codex-lb/issues/1958)) ([887cba3](https://github.com/Soju06/codex-lb/commit/887cba30b37f271f35cb3bbb600bf6f694498a4b))
* **proxy:** promote agentic HTTP continuations to reusable WebSockets ([#2247](https://github.com/Soju06/codex-lb/issues/2247)) ([ffaf687](https://github.com/Soju06/codex-lb/commit/ffaf6878db1e549a20c4472ed1fa80b7fbb17e16))
* **proxy:** publish HTTP response owners before delivery ([#2111](https://github.com/Soju06/codex-lb/issues/2111)) ([d1fd2f2](https://github.com/Soju06/codex-lb/commit/d1fd2f21fa0e0f3b5fcad3af5fada19693cd1fc1))
* **proxy:** quarantine the bridge key when the retry circuit opens on a poisoned anchor ([#1891](https://github.com/Soju06/codex-lb/issues/1891)) ([b5adf35](https://github.com/Soju06/codex-lb/commit/b5adf35079f1c1db145d1d9a0c0bd6e3cf3ff625))
* **proxy:** read the usage-limit rejection off the frame upstream actually sends ([#2449](https://github.com/Soju06/codex-lb/issues/2449)) ([143e07d](https://github.com/Soju06/codex-lb/commit/143e07d06bdf49019f5d1af42559f48049487d1f))
* **proxy:** recover Codex edge-challenge WebSocket failures ([#1994](https://github.com/Soju06/codex-lb/issues/1994)) ([b1f0996](https://github.com/Soju06/codex-lb/commit/b1f099689efb55459dfa06d5b082c236f08da5fb))
* **proxy:** recover complete native HTTP tool resends ([#2666](https://github.com/Soju06/codex-lb/issues/2666)) ([b36b1b4](https://github.com/Soju06/codex-lb/commit/b36b1b42e8fd0c94861f73885442934acc068d25))
* **proxy:** recover stale previous response anchors ([#1863](https://github.com/Soju06/codex-lb/issues/1863)) ([a347912](https://github.com/Soju06/codex-lb/commit/a347912b8334af52133bfc4436381fb78afb8888))
* **proxy:** recover tool-complete goal followups from unavailable owners ([#2121](https://github.com/Soju06/codex-lb/issues/2121)) ([b1bd367](https://github.com/Soju06/codex-lb/commit/b1bd36775d971e2aeb34933ce2e4874a886f05d5))
* **proxy:** recover unanchored quota replay ([#2069](https://github.com/Soju06/codex-lb/issues/2069)) ([81239f6](https://github.com/Soju06/codex-lb/commit/81239f6762f2f94f73d20795c295e5bd8ca3a4ae))
* **proxy:** refuse disabled model sources and spare account health from model-scoped rejections ([#1978](https://github.com/Soju06/codex-lb/issues/1978)) ([54fca65](https://github.com/Soju06/codex-lb/commit/54fca65b72d267a2dfa377fe26cb1c62da29a88f))
* **proxy:** refuse remote compaction for model-source models before account selection ([#2451](https://github.com/Soju06/codex-lb/issues/2451)) ([06bd779](https://github.com/Soju06/codex-lb/commit/06bd779add3cabd7ad3abcf75794d9e516e2e699))
* **proxy:** reject paused accounts on open WebSockets ([#2634](https://github.com/Soju06/codex-lb/issues/2634)) ([ff60842](https://github.com/Soju06/codex-lb/commit/ff60842dd2b9248b77415ba9adebe12e4695f893))
* **proxy:** release cancelled audio reservations ([#1936](https://github.com/Soju06/codex-lb/issues/1936)) ([50ddeed](https://github.com/Soju06/codex-lb/commit/50ddeed20a474d62030896dcbdfd66a1f90563f8))
* **proxy:** release reset-credit claims on cancellation ([#2015](https://github.com/Soju06/codex-lb/issues/2015)) ([630c3af](https://github.com/Soju06/codex-lb/commit/630c3af96d71766ba35c6b62a294b0a1df4df5be))
* **proxy:** release the account lease when a stream wrapper is closed early ([#2616](https://github.com/Soju06/codex-lb/issues/2616)) ([a65294a](https://github.com/Soju06/codex-lb/commit/a65294a23d46697e5bd9ef73a1900ea7a2090541))
* **proxy:** release the aiohttp ClientResponse when a routed SSE stream stops before EOF ([8afe067](https://github.com/Soju06/codex-lb/commit/8afe067968e9cedece1a473ba153040d964458d3))
* **proxy:** report duplicate tool-call replay terminal ([#2082](https://github.com/Soju06/codex-lb/issues/2082)) ([be9fa06](https://github.com/Soju06/codex-lb/commit/be9fa06f544cdd8697b630a906ed6f4df6b568db))
* **proxy:** restore trusted Codex routing hints ([#2242](https://github.com/Soju06/codex-lb/issues/2242)) ([0083bc6](https://github.com/Soju06/codex-lb/commit/0083bc639d51bc95719ee25f4918569d66bb81cd))
* **proxy:** retain upstream usage-limit reset deadline in deferred keyed health penalties ([#2728](https://github.com/Soju06/codex-lb/issues/2728)) ([438ad63](https://github.com/Soju06/codex-lb/commit/438ad63a5aae505290ba9eb14bbd2ef9193f9a09))
* **proxy:** retire a continuity owner that cannot return in time ([#2397](https://github.com/Soju06/codex-lb/issues/2397)) ([2852cf6](https://github.com/Soju06/codex-lb/commit/2852cf60c8969967c0d328114c6d290a37032d5e))
* **proxy:** retire a denied proxy-injected WebSocket anchor instead of re-injecting it ([#2248](https://github.com/Soju06/codex-lb/issues/2248)) ([6b3d031](https://github.com/Soju06/codex-lb/commit/6b3d031e52f986c4d93b5e7fdae35eb036507f09))
* **proxy:** retire a policy-excluded continuity owner that cannot return in time ([#2583](https://github.com/Soju06/codex-lb/issues/2583)) ([56f1fc0](https://github.com/Soju06/codex-lb/commit/56f1fc099fc26dbb7f322bddc18a5266c72a30af))
* **proxy:** retire cooldown-suppressed HTTP bridge sessions ([#2072](https://github.com/Soju06/codex-lb/issues/2072)) ([018659d](https://github.com/Soju06/codex-lb/commit/018659d35bd362f9aa7b85592933b2e531ea29f4))
* **proxy:** retire durably unroutable bridge continuity owners ([#2390](https://github.com/Soju06/codex-lb/issues/2390)) ([10cd71a](https://github.com/Soju06/codex-lb/commit/10cd71ad0494f89a858fe2d811fdc3ed058db9ef))
* **proxy:** retire revoked stream accounts ([#2117](https://github.com/Soju06/codex-lb/issues/2117)) ([39c50e5](https://github.com/Soju06/codex-lb/commit/39c50e50827cbaca0df75577e824b1c7786c81ca))
* **proxy:** retry accepted output-free capacity failures with a single response lifecycle ([#2127](https://github.com/Soju06/codex-lb/issues/2127)) ([dafc1a2](https://github.com/Soju06/codex-lb/commit/dafc1a21de88cea0c94124e964a02a5d046cb8bb))
* **proxy:** retry zero-event bridge socket drops once ([#2712](https://github.com/Soju06/codex-lb/issues/2712)) ([3d5b379](https://github.com/Soju06/codex-lb/commit/3d5b37918244127f3b1ff3a515c9936eadf16091))
* **proxy:** route anonymous output frames to the created response ([#2357](https://github.com/Soju06/codex-lb/issues/2357)) ([976d20b](https://github.com/Soju06/codex-lb/commit/976d20b712a703dde4b45b8150cb9b0e37668f28))
* **proxy:** sanitize rebuilt HTTP hop-by-hop headers ([5be82ef](https://github.com/Soju06/codex-lb/commit/5be82ef40d5b63ae1c54c8e25e2e0cccb5caef39))
* **proxy:** send a single Content-Type on codex control requests ([#2513](https://github.com/Soju06/codex-lb/issues/2513)) ([73f5f03](https://github.com/Soju06/codex-lb/commit/73f5f034a7afa7116bd838992859d210ac588739))
* **proxy:** set codex_lb_accounts_total from the routing snapshot refresh ([#2765](https://github.com/Soju06/codex-lb/issues/2765)) ([a28e25b](https://github.com/Soju06/codex-lb/commit/a28e25b0da96dae36f6f21ecd39259ec5784a7c2))
* **proxy:** settle accepted background JSON ([#2014](https://github.com/Soju06/codex-lb/issues/2014)) ([b328cc9](https://github.com/Soju06/codex-lb/commit/b328cc9734b8316d2877f9c117f9816ee8027e58))
* **proxy:** settle keyed streams before health ([#1989](https://github.com/Soju06/codex-lb/issues/1989)) ([da1dce6](https://github.com/Soju06/codex-lb/commit/da1dce6d65ffbf0450ac0d40f7c37d5c8cdc8ba6))
* **proxy:** stop defer-cancellation shield waits from starving the event loop ([#1969](https://github.com/Soju06/codex-lb/issues/1969)) ([6abb2ab](https://github.com/Soju06/codex-lb/commit/6abb2abb9c3786b309d61e7f0365b1ddd05d38ce))
* **proxy:** stop holding pending_lock across the settings-cache DB await ([#1972](https://github.com/Soju06/codex-lb/issues/1972)) ([69f08df](https://github.com/Soju06/codex-lb/commit/69f08df6f8799a489354824aa5048293f9af512b))
* **proxy:** stop level-cancel cascade from respinning deferred probe cleanup ([#2130](https://github.com/Soju06/codex-lb/issues/2130)) ([8dc74ba](https://github.com/Soju06/codex-lb/commit/8dc74baa0b8b79e703a39cc130e258fc4da35bd7))
* **proxy:** surface continuity_owner_conflict ahead of affinity (takeover of [#1732](https://github.com/Soju06/codex-lb/issues/1732)) ([#1941](https://github.com/Soju06/codex-lb/issues/1941)) ([2268f8c](https://github.com/Soju06/codex-lb/commit/2268f8caf1fe9d74a8734bd3f9cd8bd5152b5d3f))
* **proxy:** treat websocket close 1009 as terminal payload_too_large ([#2539](https://github.com/Soju06/codex-lb/issues/2539)) ([97b61c4](https://github.com/Soju06/codex-lb/commit/97b61c4ce77f4a15528604887a8e96fa93fce9a5))
* **proxy:** type required HTTP-bridge reconnect owner provenance ([#1988](https://github.com/Soju06/codex-lb/issues/1988)) ([4440a5a](https://github.com/Soju06/codex-lb/commit/4440a5a9ba4803e9311f294531682d2019cf6d01))
* **proxy:** use configuration_update reasoning effort ([#2665](https://github.com/Soju06/codex-lb/issues/2665)) ([6c242bd](https://github.com/Soju06/codex-lb/commit/6c242bd6cf8275c886964a87f5dfa5919f29e634))
* **quota,ops:** expirable warmup claims, post-drain cleanup budget, bounded shutdown drain ([#1977](https://github.com/Soju06/codex-lb/issues/1977)) ([343d8f8](https://github.com/Soju06/codex-lb/commit/343d8f8a199336845c3f3eacc4ab6cc45b1f2a87))
* **quota:** reject invalid planner clock times ([#2540](https://github.com/Soju06/codex-lb/issues/2540)) ([6ed4c44](https://github.com/Soju06/codex-lb/commit/6ed4c44fdeb7dc5e1ec1637feb9f5b2a73fdc851))
* **quota:** validate planner timezones and tolerate legacy keys ([#2468](https://github.com/Soju06/codex-lb/issues/2468)) ([a3aa8ca](https://github.com/Soju06/codex-lb/commit/a3aa8caa0a18129e28b28944b389ab4dbd314b1c))
* **request-logs:** keep rolling windows current ([#2019](https://github.com/Soju06/codex-lb/issues/2019)) ([58665a6](https://github.com/Soju06/codex-lb/commit/58665a6ff50f8754cc7d0f6a4d483fa2d4455817))
* **retention:** bound durable bridge cleanup work ([#1929](https://github.com/Soju06/codex-lb/issues/1929)) ([02113fd](https://github.com/Soju06/codex-lb/commit/02113fd980623c791da943eefb7d3f4c9b838aaf))
* **routing:** deprioritize accounts upstream keeps rejecting as overloaded for fresh selection ([#2137](https://github.com/Soju06/codex-lb/issues/2137)) ([7b0f717](https://github.com/Soju06/codex-lb/commit/7b0f717501c20b1a7be5534246539d88a8e058e4))
* **routing:** resolve soft-drain from the dashboard snapshot on background paths ([#2233](https://github.com/Soju06/codex-lb/issues/2233)) ([6cdf29e](https://github.com/Soju06/codex-lb/commit/6cdf29efb930145424a03f6271927d62a0939327))
* **scim:** enforce body limits while reading the stream ([#2541](https://github.com/Soju06/codex-lb/issues/2541)) ([0a6d185](https://github.com/Soju06/codex-lb/commit/0a6d185a19a4246a7aefe1df7982651343041463))
* **security:** bind firewall to raw peer ([#1987](https://github.com/Soju06/codex-lb/issues/1987)) ([40fda3b](https://github.com/Soju06/codex-lb/commit/40fda3b3a2542e57da124674fa6878aaf3f7c27e))
* **settings:** make dashboard values authoritative — NULL-inherit caps, telemetry decision wins over env ([#2186](https://github.com/Soju06/codex-lb/issues/2186)) ([8038e6d](https://github.com/Soju06/codex-lb/commit/8038e6d49b23563b9a806c62c4b3579e2351579b))
* **settings:** remove CODEX_LB_UPSTREAM_STREAM_TRANSPORT; dashboard owns upstream transport ([#2192](https://github.com/Soju06/codex-lb/issues/2192)) ([39a8b96](https://github.com/Soju06/codex-lb/commit/39a8b96ace6ddee75fc5ac97a8abb73938d1783a))
* **shutdown:** bound managed HTTP client close ([#2630](https://github.com/Soju06/codex-lb/issues/2630)) ([493603c](https://github.com/Soju06/codex-lb/commit/493603cb6746189903f082432272e6f016ba40bd))
* **shutdown:** deny WebSocket upgrades during drain with 503 instead of a pre-handshake close ([#2255](https://github.com/Soju06/codex-lb/issues/2255)) ([3b75bb2](https://github.com/Soju06/codex-lb/commit/3b75bb2d0299a877c21becd96942978f0fa73238))
* **shutdown:** let DB-owning background tasks finish before cancelling them ([#2506](https://github.com/Soju06/codex-lb/issues/2506)) ([6b5d26b](https://github.com/Soju06/codex-lb/commit/6b5d26bc0581147413bae1d13bf13b4d328d58d3))
* **sse:** propagate source timeouts instead of spinning heartbeats ([#2681](https://github.com/Soju06/codex-lb/issues/2681)) ([5c59226](https://github.com/Soju06/codex-lb/commit/5c59226fb4442d9d3f020ec970f208c9550eee45))
* **telemetry:** map codex_cli_rs user agent to codex-cli family ([#2517](https://github.com/Soju06/codex-lb/issues/2517)) ([402c2f5](https://github.com/Soju06/codex-lb/commit/402c2f519144c2b25a01f815d380e54b7be2869e))
* **test:** follow the rustls and aws-lc-rs pins bumped in [#2453](https://github.com/Soju06/codex-lb/issues/2453) ([#2454](https://github.com/Soju06/codex-lb/issues/2454)) ([74dddf2](https://github.com/Soju06/codex-lb/commit/74dddf21cf7593e7b4a6d2a3df95032ce2622ab0))
* **test:** settle the viewport before measuring and tolerate drain poll timeouts ([#2495](https://github.com/Soju06/codex-lb/issues/2495)) ([c6c1688](https://github.com/Soju06/codex-lb/commit/c6c16887db6163b846d7b4fc2254b4c3cbf886ec))
* **transcribe:** make subscription transcription reservation release cancellation-safe ([#1966](https://github.com/Soju06/codex-lb/issues/1966)) ([a6b499b](https://github.com/Soju06/codex-lb/commit/a6b499b097755168dc41fd93ca491fce75ff599f))
* **ui:** constrain API key dialog to viewport ([#1884](https://github.com/Soju06/codex-lb/issues/1884)) ([ef1130a](https://github.com/Soju06/codex-lb/commit/ef1130aca400d06f2ee3bec59fecf396d3e05243))
* **ui:** constrain model source dialogs to viewport ([#2059](https://github.com/Soju06/codex-lb/issues/2059)) ([68dfc0e](https://github.com/Soju06/codex-lb/commit/68dfc0e014e9959f30f21fe4d27ca7f0d49ea042))
* **ui:** keep password-manager suggestions clickable over dialogs ([#2604](https://github.com/Soju06/codex-lb/issues/2604)) ([df2b0ae](https://github.com/Soju06/codex-lb/commit/df2b0ae02d12d68fc2e4323c58c1f8fca6305e25))
* **ui:** offer the reactivate action for deactivated accounts ([#2060](https://github.com/Soju06/codex-lb/issues/2060)) ([0f6a31c](https://github.com/Soju06/codex-lb/commit/0f6a31c56ac30804ca1c0fac27ca02c6f59bf2b0))
* **usage:** account for Astra ultrafast token pricing ([#2547](https://github.com/Soju06/codex-lb/issues/2547)) ([1c7b8d2](https://github.com/Soju06/codex-lb/commit/1c7b8d2ec47d951430c6a93a033f9e425438f4da))
* **usage:** account for cache-write tokens ([#2504](https://github.com/Soju06/codex-lb/issues/2504)) ([0e2693c](https://github.com/Soju06/codex-lb/commit/0e2693ca0c691364298f216b849410d8b2d67f2d))
* **usage:** align reset recovery baseline timestamp precision ([#2710](https://github.com/Soju06/codex-lb/issues/2710)) ([e1edb76](https://github.com/Soju06/codex-lb/commit/e1edb7612a6752ed065e5330eb5496d54decb8c5))
* **usage:** deactivate accounts only on explicit terminal signals, not bare 404/402 ([#2055](https://github.com/Soju06/codex-lb/issues/2055)) ([caad3d4](https://github.com/Soju06/codex-lb/commit/caad3d4088de0e98eef3805d90b40aa57e039dba))
* **usage:** lift the 429 cooldown after an upstream-confirmed reset credit ([#2640](https://github.com/Soju06/codex-lb/issues/2640)) ([c15b425](https://github.com/Soju06/codex-lb/commit/c15b4258679042917093073f2792ab98023edccb))
* **usage:** price gpt-6.2 astra and sol ([#2739](https://github.com/Soju06/codex-lb/issues/2739)) ([e8b5093](https://github.com/Soju06/codex-lb/commit/e8b50934cba5d7cd0a9fa4c8d02bdde485d0a1e7))
* **usage:** recover accounts after confirmed quota resets ([#2702](https://github.com/Soju06/codex-lb/issues/2702)) ([ce26678](https://github.com/Soju06/codex-lb/commit/ce2667856989f59bbb9681dff1b71d993d853b69))
* **utils:** consume a shared future's exception when no waiter is left ([#2427](https://github.com/Soju06/codex-lb/issues/2427)) ([f94dd50](https://github.com/Soju06/codex-lb/commit/f94dd509cbdc3a17fd5d1f55495d915db5258ab3))
* **warmup:** preserve live reset evidence across skipped polls ([#2326](https://github.com/Soju06/codex-lb/issues/2326)) ([cc0b17b](https://github.com/Soju06/codex-lb/commit/cc0b17b88c8b2f4d941164bbeb0c26d874dd24e3))
* **warmup:** restore reset usage threshold ([#2122](https://github.com/Soju06/codex-lb/issues/2122)) ([277d900](https://github.com/Soju06/codex-lb/commit/277d9006ff6a984b2dc4a0a85c89a838f05c2a00))
* **warmup:** warm unused Free quota once ([#2205](https://github.com/Soju06/codex-lb/issues/2205)) ([a7785a8](https://github.com/Soju06/codex-lb/commit/a7785a80b55ab53fcae2a968eb74d79885d0f981))


### Performance Improvements

* **bridge:** resolve the prewarm snapshot only for eligible payloads ([#2340](https://github.com/Soju06/codex-lb/issues/2340)) ([c52941a](https://github.com/Soju06/codex-lb/commit/c52941a4ca66a62a85b1a68e0905296f0546a54d))
* **dashboard:** bound projection history to the EWMA tail plus a 3h floor and cheapen per-row hydration/signature ([4808f63](https://github.com/Soju06/codex-lb/commit/4808f6381870ef16d5a3a716ffdc4d2cae7d09f4))
* **dashboard:** bound the raw tail of the conversation presence union to constant windows ([#2235](https://github.com/Soju06/codex-lb/issues/2235)) ([a408b57](https://github.com/Soju06/codex-lb/commit/a408b57a6e879a4a2b7ddb66cfbe3aca3915ab5a))
* **dashboard:** memoize weekly demand delta aggregates with a short TTL ([#2236](https://github.com/Soju06/codex-lb/issues/2236)) ([913c6eb](https://github.com/Soju06/codex-lb/commit/913c6eb5a3b7d7c9e65ffdc34badd62250e0f5c6))
* **egress:** batch ready SSE output writes ([c476104](https://github.com/Soju06/codex-lb/commit/c4761043badb9edcbe4a8d9324ed0e66033b818c))
* **http-bridge:** drain queued transcript batches without interval waits ([#2303](https://github.com/Soju06/codex-lb/issues/2303)) ([9061df9](https://github.com/Soju06/codex-lb/commit/9061df915bfcfd02e9772999e4ca817d5eccc896))
* **proxy-responses:** compute to_payload once per bridge prepare and early-exit the 8 KiB usage estimate ([f39539d](https://github.com/Soju06/codex-lb/commit/f39539dbb9453a475b3301eb4ec082430e3145e6))
* **proxy-responses:** parse each bridge SSE event once and relay unchanged upstream JSON text without re-dump ([55db6d7](https://github.com/Soju06/codex-lb/commit/55db6d77cb9e58b4f14ebcfd78db5a50e54674a9))
* **proxy-responses:** reuse the reader wakeup task and use fast_acquire locks in the HTTP-bridge relay loop ([2cf2efe](https://github.com/Soju06/codex-lb/commit/2cf2efe768fc20370cefbabf7918d0aa578620e1))
* **proxy-responses:** stamp the account installation id once per request via identity memo and client_metadata splice ([0b127a9](https://github.com/Soju06/codex-lb/commit/0b127a9c0b97de57f11da5f9a5ef0ddc1ae3b0c3))
* **proxy:** clone selection-cache Account/UsageHistory rows via new_instance + instance_dict instead of the ORM constructor ([4d6fada](https://github.com/Soju06/codex-lb/commit/4d6fada977f5e894d54d2d8943083d4e04a9fc20))
* **proxy:** replace the last BaseHTTPMiddleware (image route started_at) with a pure ASGI middleware ([d771aa0](https://github.com/Soju06/codex-lb/commit/d771aa0fc670fc3cde821a34eaf7b240d86f6953))
* **proxy:** share one process-wide SSLContext across per-call Codex sessions ([862efac](https://github.com/Soju06/codex-lb/commit/862efac3d11628817906974060bacfe7e3eafb6a))
* **proxy:** stop deep-validating and re-dumping passthrough JSON fields (input/tools/messages) in request models ([972a734](https://github.com/Soju06/codex-lb/commit/972a7341fa1fb19653ec21444e877324f357d8a2))
* **quota-planner:** reduce demand history per slot inside the database ([#2138](https://github.com/Soju06/codex-lb/issues/2138)) ([3d4d11a](https://github.com/Soju06/codex-lb/commit/3d4d11a6d17cd3b262c592620fb83eecbb8eceda))
* **reports:** serve historical reports from permanent aggregates ([#2227](https://github.com/Soju06/codex-lb/issues/2227)) ([3987abf](https://github.com/Soju06/codex-lb/commit/3987abfdf4a9cf372dde2f6694df2e4469bee602))
* **request-logs:** add live-row partial indexes for facet option queries ([#2246](https://github.com/Soju06/codex-lb/issues/2246)) ([44c635b](https://github.com/Soju06/codex-lb/commit/44c635b900b4e073069ef59391132e3081074adf))
* **request-logs:** speed up SQLite filter options ([#2253](https://github.com/Soju06/codex-lb/issues/2253)) ([8e6e260](https://github.com/Soju06/codex-lb/commit/8e6e260ae0c3ab6ebcdbbb2d9dd7528ea4156a7a))
* **usage:** cap SQLite bulk usage history reads per account ([#2484](https://github.com/Soju06/codex-lb/issues/2484)) ([70effa3](https://github.com/Soju06/codex-lb/commit/70effa3a669824ff5763a408a56eb44b1b480bfb))


### Reverts

* **bridge:** restore the recovery-dispatch claim and its fence ([#2383](https://github.com/Soju06/codex-lb/issues/2383)) ([a096b60](https://github.com/Soju06/codex-lb/commit/a096b6092f7d43b5c59d823a4aefc1b08b6b7f6b))
* **overflow:** remove the subscription-exhaustion model-source fallback ([#2416](https://github.com/Soju06/codex-lb/issues/2416)) ([982125a](https://github.com/Soju06/codex-lb/commit/982125a334fea281af10a562b9b28c4db1afbff7))


### Documentation

* add @TheFoolThatDoesntBelongToThisEra as a contributor ([#2621](https://github.com/Soju06/codex-lb/issues/2621)) ([1faf762](https://github.com/Soju06/codex-lb/commit/1faf762defe4ecc6eb863358750a06671b8244bd))
* add codex-lb-status community companion ([#2116](https://github.com/Soju06/codex-lb/issues/2116)) ([b383d09](https://github.com/Soju06/codex-lb/commit/b383d09dd0bf157cbb15288a4155a253034cd6bb))
* align agent instructions with Astra prompt guidance ([#2310](https://github.com/Soju06/codex-lb/issues/2310)) ([1143c0e](https://github.com/Soju06/codex-lb/commit/1143c0e7754ac10b31a9a4ed530ae03f326a859e))
* **auth:** On installations sharing a database, stop all old replicas before running the migration that drops legacy dashboard credentials. Start the new replicas after migration completes. Old replicas read the removed columns and fail if they keep serving during the upgrade. Rollback is supported only to the immediately previous release. Run its documented schema downgrade before starting the old image ([#2402](https://github.com/Soju06/codex-lb/issues/2402)). ([0a43bea](https://github.com/Soju06/codex-lb/commit/0a43bea21b8ead1dbb62df04f4918d4ec5fb77c2))
* **codex:** enable API-key model discovery in setup examples ([#2543](https://github.com/Soju06/codex-lb/issues/2543)) ([416a322](https://github.com/Soju06/codex-lb/commit/416a322dad28d3cef1dbed547b7e8b0458c7ed79))
* **community:** list macOS companions ([#1869](https://github.com/Soju06/codex-lb/issues/1869)) ([dfdd2d4](https://github.com/Soju06/codex-lb/commit/dfdd2d421dfc28ccac1726ca2593d2f1ae944291))
* **companions:** add Codex LB for Omarchy ([#2172](https://github.com/Soju06/codex-lb/issues/2172)) ([7887ef1](https://github.com/Soju06/codex-lb/commit/7887ef1cdffe8e7ef015452cf85f99ce5df5bdcf))
* **companions:** add Codex-LB Rates ([#2346](https://github.com/Soju06/codex-lb/issues/2346)) ([8eeaad9](https://github.com/Soju06/codex-lb/commit/8eeaad9f695811dee55373de68fba1975c3cd2d5))
* declare native web search support in Codex examples ([#2516](https://github.com/Soju06/codex-lb/issues/2516)) ([c1a26b7](https://github.com/Soju06/codex-lb/commit/c1a26b7123160dc82bfb65d53d5f003ed8e3c8ba))
* **helm:** document the pre-1.13 StatefulSet migration shim and its deprecation ([#2230](https://github.com/Soju06/codex-lb/issues/2230)) ([a8bd1f6](https://github.com/Soju06/codex-lb/commit/a8bd1f6dfe2727890bf8a36e61dd41b411ccf0bb))
* **helm:** For Helm releases still on a chart older than 1.13.0, schedule a maintenance window and upgrade to 1.24.x first. Verify that the workload StatefulSet is ready, the public Service selects codex-lb.soju.dev/traffic=workload, and the old Deployment is gone before upgrading to 1.25.0. Remove migration.serviceSelectorMode from your values ([#2333](https://github.com/Soju06/codex-lb/issues/2333)). ([07f42aa](https://github.com/Soju06/codex-lb/commit/07f42aa73e457dbe3b268087c066521904dd649d))
* **images:** clarify model discovery and direct API usage ([#2733](https://github.com/Soju06/codex-lb/issues/2733)) ([902b216](https://github.com/Soju06/codex-lb/commit/902b216cd5b5dd4104c33dae4662ac9ca9a7e442))
* **openspec:** archive 14 completed and fully-synced changes ([#2181](https://github.com/Soju06/codex-lb/issues/2181)) ([85fcb8d](https://github.com/Soju06/codex-lb/commit/85fcb8decb5f9881dc34cd0ecced6a413d2250fb))
* **openspec:** archive 157 landed changes (Tier A, batches A01–A09) ([#2216](https://github.com/Soju06/codex-lb/issues/2216)) ([8a6ecc9](https://github.com/Soju06/codex-lb/commit/8a6ecc933f549d4e6753d14eaf7cb67ca6f33252))
* **openspec:** archive the dashboard-managed settings changes from C2 ([#2229](https://github.com/Soju06/codex-lb/issues/2229)) ([88264ff](https://github.com/Soju06/codex-lb/commit/88264ff8413ef1770cfec0aec516018fb23479bd))
* **openspec:** archive the landed campaign changes and repair one stale delta ([#2359](https://github.com/Soju06/codex-lb/issues/2359)) ([789a2dd](https://github.com/Soju06/codex-lb/commit/789a2dd3d658b9a9382d88338dd71684e6bd5c59))
* **openspec:** archive the round-3 settings changes ([#2293](https://github.com/Soju06/codex-lb/issues/2293)) ([ef1af87](https://github.com/Soju06/codex-lb/commit/ef1af872d9d79eb2dad12e0a58b332c059c4888d))
* **openspec:** codify configuration tiers — dashboard is primary, env is bootstrap/topology only ([#2182](https://github.com/Soju06/codex-lb/issues/2182)) ([66b26fa](https://github.com/Soju06/codex-lb/commit/66b26fa8f2f82c196cff645ec01cfadafa95a2b4))
* **openspec:** propose relocating anchored turns across accounts ([#2374](https://github.com/Soju06/codex-lb/issues/2374)) ([3d23d53](https://github.com/Soju06/codex-lb/commit/3d23d53f89dbbaa2353040a30451cf90ca48ee92))
* **openspec:** propose walking the account pool before surfacing a 429 ([#2373](https://github.com/Soju06/codex-lb/issues/2373)) ([5918362](https://github.com/Soju06/codex-lb/commit/5918362e8a6898817e97ef1fa408d0b74da02c81))
* **openspec:** replace archive-generated Purpose stubs with real purpose statements ([#2228](https://github.com/Soju06/codex-lb/issues/2228)) ([a97ffc3](https://github.com/Soju06/codex-lb/commit/a97ffc3217f1cbc1c9f1a3ed48ab7813bb034439))
* **openspec:** sync and archive the remaining landed changes (Tier B + holds) ([#2219](https://github.com/Soju06/codex-lb/issues/2219)) ([3e78b0b](https://github.com/Soju06/codex-lb/commit/3e78b0b646eca38e277a89d706f7dc9f1e94a5aa))
* **proxy:** restore native stream documentation with patched urllib3 ([#2595](https://github.com/Soju06/codex-lb/issues/2595)) ([a563790](https://github.com/Soju06/codex-lb/commit/a563790abe7b30612b53dbacc9d6341e04c5293e))
* resolve stale archive-conditionals, broken links and template placeholders ([#2180](https://github.com/Soju06/codex-lb/issues/2180)) ([8356d35](https://github.com/Soju06/codex-lb/commit/8356d35bd1316f7be860f027250ec1290ab3a784))
* use GPT-6 Astra in current client examples ([#2312](https://github.com/Soju06/codex-lb/issues/2312)) ([b65b66e](https://github.com/Soju06/codex-lb/commit/b65b66e784363f8d9fbc91d6b53f49842f46b5d5))
* **zh-CN:** fix wrong provider name and retired model slug in client config ([#2178](https://github.com/Soju06/codex-lb/issues/2178)) ([a2678f4](https://github.com/Soju06/codex-lb/commit/a2678f43d3bfb2b55b137beba7b6b6a6f39a3ed1))
* **zh-CN:** mirror the English README structure and point to the docs site ([#2210](https://github.com/Soju06/codex-lb/issues/2210)) ([d7e8c0e](https://github.com/Soju06/codex-lb/commit/d7e8c0e21c13e0ec04a563855972733476ca84b0))


### Code Refactoring

* **config:** remove dead and deprecated CODEX_LB_* env fields, rotate removed-settings warning list ([#2190](https://github.com/Soju06/codex-lb/issues/2190)) ([fe2915d](https://github.com/Soju06/codex-lb/commit/fe2915dde482b62e5859edf541b35a1facddf850))

## [1.24.0](https://github.com/Soju06/codex-lb/compare/v1.23.0...v1.24.0) (2026-08-26)


### Features

* **api-keys:** allow per-key reasoning effort policies ([#1642](https://github.com/Soju06/codex-lb/issues/1642)) ([ed31b7d](https://github.com/Soju06/codex-lb/commit/ed31b7da3d225aac30fc42c7c0d128f10955b58e))
* **config:** timeout-invariant linter — validate deadline/TTL inequalities at startup and in CI ([#1622](https://github.com/Soju06/codex-lb/issues/1622)) ([d148dd9](https://github.com/Soju06/codex-lb/commit/d148dd9a42dca3088e8063aca8a21682f9bf7fb6))
* **db:** report SQLite write transactions that outlive the busy timeout ([#1752](https://github.com/Soju06/codex-lb/issues/1752)) ([6464e96](https://github.com/Soju06/codex-lb/commit/6464e96f78bdc62c643d9285143b72152e9a0742))
* **frontend:** configure model-source reasoning efforts ([#1848](https://github.com/Soju06/codex-lb/issues/1848)) ([eab7155](https://github.com/Soju06/codex-lb/commit/eab71553aee660fdb31122e9feb61a0e6c367904))
* **model-sources:** advertise operator-declared reasoning efforts ([#1661](https://github.com/Soju06/codex-lb/issues/1661)) ([f1c8d5c](https://github.com/Soju06/codex-lb/commit/f1c8d5cd19947d76191fea8da8c07a69df493f83))
* **model-sources:** embeddings source capability ([#1776](https://github.com/Soju06/codex-lb/issues/1776)) ([4d0f0ff](https://github.com/Soju06/codex-lb/commit/4d0f0ffc64df11a6800397497512abeb5478bce2))
* **proxy:** report websocket cleanup phase ([#1726](https://github.com/Soju06/codex-lb/issues/1726)) ([0c8d921](https://github.com/Soju06/codex-lb/commit/0c8d921906735352ef60c0a445be455daa35249d))
* **proxy:** support Ultrafast service tier ([#1734](https://github.com/Soju06/codex-lb/issues/1734)) ([d522a4d](https://github.com/Soju06/codex-lb/commit/d522a4de0740b530b22775ed6d2fe3959e3ca178))
* **reports:** Add API Key Filtering to Reports Dashboard ([#1728](https://github.com/Soju06/codex-lb/issues/1728)) ([1f65f80](https://github.com/Soju06/codex-lb/commit/1f65f8093458d551979bd237d8304ed70b50c390))
* **reset-credits:** add refresh scheduler enable toggle ([#1701](https://github.com/Soju06/codex-lb/issues/1701)) ([6509dd0](https://github.com/Soju06/codex-lb/commit/6509dd0d4a577908e5940f35ba4c5ab6d66f23bc))
* **telemetry:** anonymous usage telemetry with informed opt-out consent ([#1618](https://github.com/Soju06/codex-lb/issues/1618)) ([debd7cf](https://github.com/Soju06/codex-lb/commit/debd7cf63c173e1e7b2982ff171bf1564c150c5a))
* **telemetry:** report consent state and send a decision-time opt-out signal ([#1835](https://github.com/Soju06/codex-lb/issues/1835)) ([1541ee8](https://github.com/Soju06/codex-lb/commit/1541ee83105edd9a06062f6bcc617f9dab595a66))
* **ui:** customize dashboard request-log columns ([#1503](https://github.com/Soju06/codex-lb/issues/1503)) ([138aa9f](https://github.com/Soju06/codex-lb/commit/138aa9f15c6ebea998335afae06475d8834fe7d6))
* **ui:** surface reasoning token usage ([#1801](https://github.com/Soju06/codex-lb/issues/1801)) ([8e7589e](https://github.com/Soju06/codex-lb/commit/8e7589e4286869b9030eb1b19726297c63852ed3))


### Bug Fixes

* **accounts:** recover Free accounts after reset ([#1700](https://github.com/Soju06/codex-lb/issues/1700)) ([b43d0c8](https://github.com/Soju06/codex-lb/commit/b43d0c8bb3101932436dc9ff6fadb9034b4d3b03))
* **auth:** guard the refresh singleflight negative cache by successor ownership ([#1652](https://github.com/Soju06/codex-lb/issues/1652)) ([4ace71e](https://github.com/Soju06/codex-lb/commit/4ace71e8044e5180905f7a53f2d00d010cd43233))
* **cache:** keep an aborted invalidation bump queued ([#1748](https://github.com/Soju06/codex-lb/issues/1748)) ([7148810](https://github.com/Soju06/codex-lb/commit/71488100f71b5b132ed9c86b8cddbb63991842a9))
* **chat:** omit unset tools on mapped Responses payloads ([#1725](https://github.com/Soju06/codex-lb/issues/1725)) ([db5776c](https://github.com/Soju06/codex-lb/commit/db5776c288b5c709d665c1dcaa9298ae8c390e6a))
* **compact:** omit oversized non-state tool tail ([#1235](https://github.com/Soju06/codex-lb/issues/1235)) ([edb3734](https://github.com/Soju06/codex-lb/commit/edb37348f19a5015c3b90e0509ed92179e3716da))
* **compact:** recover previous-response-pinned compaction from quota-excluded owners ([#1780](https://github.com/Soju06/codex-lb/issues/1780)) ([120af75](https://github.com/Soju06/codex-lb/commit/120af7520cae7d51fb66c731d9d4578e416ce93f))
* **dashboard:** distinguish first-run empty states from filter mismatch ([#1729](https://github.com/Soju06/codex-lb/issues/1729)) ([e439043](https://github.com/Soju06/codex-lb/commit/e439043d4ad2869ca992d3d9bbb632b814406013))
* **dashboard:** exclude cancelled/client_disconnected from error rate ([#1696](https://github.com/Soju06/codex-lb/issues/1696)) ([8a7d956](https://github.com/Soju06/codex-lb/commit/8a7d9560571478a435f66f082b7656a6e9313f14))
* **dashboard:** pin web asset MIME types against poisoned OS registries ([#1709](https://github.com/Soju06/codex-lb/issues/1709)) ([2164b8c](https://github.com/Soju06/codex-lb/commit/2164b8c0656b3a8539ccdf8a4a8655a788af9ae8)), closes [#1698](https://github.com/Soju06/codex-lb/issues/1698)
* **dashboard:** preserve cancelled request count ([#1766](https://github.com/Soju06/codex-lb/issues/1766)) ([ef9c68e](https://github.com/Soju06/codex-lb/commit/ef9c68e0fbc553ff83c374e4dcb7a3c079b163a9))
* **dashboard:** separate quota and purchased credits ([#1670](https://github.com/Soju06/codex-lb/issues/1670)) ([4a08d96](https://github.com/Soju06/codex-lb/commit/4a08d968f34aeec423892c02775769335590619f))
* **dashboard:** show cancellation totals in reports ([#1772](https://github.com/Soju06/codex-lb/issues/1772)) ([5d27f7f](https://github.com/Soju06/codex-lb/commit/5d27f7f0cc2fea37ce2e3786ea08660f008dd694))
* **dashboard:** show cancelled request logs ([#1769](https://github.com/Soju06/codex-lb/issues/1769)) ([5f2f726](https://github.com/Soju06/codex-lb/commit/5f2f7266163f93b8fe5df6295fae6342bc51945b))
* **dashboard:** surface upstream route metadata ([#1767](https://github.com/Soju06/codex-lb/issues/1767)) ([e359d49](https://github.com/Soju06/codex-lb/commit/e359d490befc87d27f198b528a67685ee7a8503e))
* **db:** add postgres shm_size and raise default pool headroom ([#1791](https://github.com/Soju06/codex-lb/issues/1791)) ([539cf93](https://github.com/Soju06/codex-lb/commit/539cf934ea654efbc915bad17ea84a87c07afa4d))
* **db:** bound wedged SQLite session teardown and reclaim the connection ([#1778](https://github.com/Soju06/codex-lb/issues/1778)) ([9eedb2c](https://github.com/Soju06/codex-lb/commit/9eedb2c8f4aa809715484e1c7607e6f0219b4ccf))
* **db:** repair retired identity/warmup migration stamp ([#1847](https://github.com/Soju06/codex-lb/issues/1847)) ([b6c217f](https://github.com/Soju06/codex-lb/commit/b6c217fada24c8a7b7e2c77af6bce3e2d7a2d3e2))
* **docker:** upgrade util-linux family in runtime image for CVE-2026-53615 ([#1796](https://github.com/Soju06/codex-lb/issues/1796)) ([0a4c0a1](https://github.com/Soju06/codex-lb/commit/0a4c0a1071cfe2e91357d8dc34b433cb511b1aec))
* **helm:** bind TTFT dashboard SQL datasource ([#1827](https://github.com/Soju06/codex-lb/issues/1827)) ([8abd507](https://github.com/Soju06/codex-lb/commit/8abd50778dd15131fac01f6a40d8e07a1bcebf54))
* **http-bridge:** classify recovery error frames and poison same-anchor eventless failures ([#1841](https://github.com/Soju06/codex-lb/issues/1841)) ([01f089c](https://github.com/Soju06/codex-lb/commit/01f089c359dadc2cc75b0719addc646e116624a5))
* **http-bridge:** dedupe retry circuit failures per send ([#1743](https://github.com/Soju06/codex-lb/issues/1743)) ([5780a27](https://github.com/Soju06/codex-lb/commit/5780a27f8c77f033ece2d144cb25ff89fb9db679))
* **http-bridge:** keep idle retirements out of retry circuit ([#1677](https://github.com/Soju06/codex-lb/issues/1677)) ([7c46719](https://github.com/Soju06/codex-lb/commit/7c4671980094135b9094278d2ebb374c7cb22655))
* **http-bridge:** keep missing-created watchdog armed after prelude and handle stale API-key activity ([#1580](https://github.com/Soju06/codex-lb/issues/1580)) ([0eb0ee7](https://github.com/Soju06/codex-lb/commit/0eb0ee7939309dfd264f56a88d1bbcb519fde5c6))
* **http-bridge:** preserve goal-restart recovery across reconnects ([#1680](https://github.com/Soju06/codex-lb/issues/1680)) ([5dc6081](https://github.com/Soju06/codex-lb/commit/5dc6081e41b7abe8670ea4565758246ef9f173b9))
* **http-bridge:** refuse foreign claims on live DRAINING leases ([#1722](https://github.com/Soju06/codex-lb/issues/1722)) ([b50cb86](https://github.com/Soju06/codex-lb/commit/b50cb86659f0cebdc4abd8e200556a54e62e17da))
* **models:** apply context-window overrides to /v1 input context fields ([#1808](https://github.com/Soju06/codex-lb/issues/1808)) ([c750dcf](https://github.com/Soju06/codex-lb/commit/c750dcfe64961c7d538c75367e9ee509fe8c9052))
* **models:** correct GPT-5.6 context windows ([#1691](https://github.com/Soju06/codex-lb/issues/1691)) ([8488bc4](https://github.com/Soju06/codex-lb/commit/8488bc462a46be07ae70f805ff6bf351f0ba4d97))
* **models:** raise GPT-5.6 bootstrap max_context_window to 872k ([#1813](https://github.com/Soju06/codex-lb/issues/1813)) ([1add104](https://github.com/Soju06/codex-lb/commit/1add1041b61e7b20ea104a91dd6331f03db904c7))
* **proxy:** abandon unavailable owner on thread-scoped goal restart ([#1764](https://github.com/Soju06/codex-lb/issues/1764)) ([17ae866](https://github.com/Soju06/codex-lb/commit/17ae866e2f6fd3d2daa1f1c4a0b2a8d0a5d2f25b))
* **proxy:** absorb replay-safe compaction recovery ([#1849](https://github.com/Soju06/codex-lb/issues/1849)) ([c597226](https://github.com/Soju06/codex-lb/commit/c597226cf139ec1e80117b72f02b7a18bef3645f))
* **proxy:** add explicit Daybreak capability routing ([#1742](https://github.com/Soju06/codex-lb/issues/1742)) ([0031e3d](https://github.com/Soju06/codex-lb/commit/0031e3d468747d63d8573139eabcaa0594891aef))
* **proxy:** bind account-bound retries to dispatch owner ([#1829](https://github.com/Soju06/codex-lb/issues/1829)) ([3381938](https://github.com/Soju06/codex-lb/commit/3381938aa278d7f3cd371bdd76c7914856586bf8))
* **proxy:** classify parameterless previous response errors ([#1818](https://github.com/Soju06/codex-lb/issues/1818)) ([eeab46a](https://github.com/Soju06/codex-lb/commit/eeab46a5edf5be16ff2915edc21a7f6a9a424717))
* **proxy:** close non-stream chat collect and map error status ([#1712](https://github.com/Soju06/codex-lb/issues/1712)) ([a85f71d](https://github.com/Soju06/codex-lb/commit/a85f71dbec6f56d417bd663c3e63e7431267554e))
* **proxy:** compact transport switch + trigger canonicalization (supersedes [#1749](https://github.com/Soju06/codex-lb/issues/1749)) ([#1809](https://github.com/Soju06/codex-lb/issues/1809)) ([0481ed9](https://github.com/Soju06/codex-lb/commit/0481ed996ab128ae67ff311a9c69699e98890d7b))
* **proxy:** complete disconnect cleanup — pool leak, charged reservation, mutable terminal reason ([#1645](https://github.com/Soju06/codex-lb/issues/1645)) ([6cf7e61](https://github.com/Soju06/codex-lb/commit/6cf7e61d7719654a62fb3132a21ae5f19ad8dba1))
* **proxy:** demote quarantined bridge reattach keys ([#1730](https://github.com/Soju06/codex-lb/issues/1730)) ([5e1f568](https://github.com/Soju06/codex-lb/commit/5e1f568f3a2772b4d1162a5e325d056cae7daa39))
* **proxy:** do not rewrite thread locality for a file-pin owner ([#1765](https://github.com/Soju06/codex-lb/issues/1765)) ([34ef7b2](https://github.com/Soju06/codex-lb/commit/34ef7b262ecabc597be0c7dd73978dc24973ee82))
* **proxy:** drop malformed compact item ids ([#1815](https://github.com/Soju06/codex-lb/issues/1815)) ([812265d](https://github.com/Soju06/codex-lb/commit/812265d11c0faa470da1db1b689442afa2b93869))
* **proxy:** durably recover hard HTTP bridge operations ([#1657](https://github.com/Soju06/codex-lb/issues/1657)) ([7a0b671](https://github.com/Soju06/codex-lb/commit/7a0b67192140ab307b911719189c52f4fa87033d))
* **proxy:** fence successor bridge claims against the retiring predecessor ([#1751](https://github.com/Soju06/codex-lb/issues/1751)) ([2c0dc5b](https://github.com/Soju06/codex-lb/commit/2c0dc5b8eec16d3e8c413f144cd62c583f43847d))
* **proxy:** guard model-transition owner-conflict fork ([#1619](https://github.com/Soju06/codex-lb/issues/1619)) ([52092bc](https://github.com/Soju06/codex-lb/commit/52092bc91fd81d7a18655eab403f02ff6895dd80))
* **proxy:** hold fenced hard turns through cooldown ([#1739](https://github.com/Soju06/codex-lb/issues/1739)) ([6ff51cd](https://github.com/Soju06/codex-lb/commit/6ff51cd69c564499e4371ee755eecab8d80b262d))
* **proxy:** keep abrupt eventless websocket drops account-neutral ([#1777](https://github.com/Soju06/codex-lb/issues/1777)) ([6c97ad6](https://github.com/Soju06/codex-lb/commit/6c97ad6265100c4ac3489e15a247d73ab45866fb))
* **proxy:** keep file-pin owner on soft 1011 reconnect ([#1761](https://github.com/Soju06/codex-lb/issues/1761)) ([f694c44](https://github.com/Soju06/codex-lb/commit/f694c449479dd1b204e93ee27bf599f9a5c6b86c))
* **proxy:** keep stream idle timeouts account-neutral ([#1718](https://github.com/Soju06/codex-lb/issues/1718)) ([64da340](https://github.com/Soju06/codex-lb/commit/64da340ab72580d8762ba9cda8a1fed9c9bb30be))
* **proxy:** normalize single-account warmup failures ([#1774](https://github.com/Soju06/codex-lb/issues/1774)) ([f92bc90](https://github.com/Soju06/codex-lb/commit/f92bc906ee06079e307866cff548b75435b46c49))
* **proxy:** O(1) shared-future admission waits + event-loop lag watchdog ([#1842](https://github.com/Soju06/codex-lb/issues/1842)) ([ed2c94d](https://github.com/Soju06/codex-lb/commit/ed2c94d4b8ece64455233e5293d44ec0f263e6bc))
* **proxy:** persist file ownership across replicas ([#1521](https://github.com/Soju06/codex-lb/issues/1521)) ([2cd52e4](https://github.com/Soju06/codex-lb/commit/2cd52e44b4136bdc76b425cca1bd767335f43754))
* **proxy:** preserve compact terminal error type ([#1824](https://github.com/Soju06/codex-lb/issues/1824)) ([78d63e5](https://github.com/Soju06/codex-lb/commit/78d63e5a840c1cc6a34a03cb002eac9b3e041f7e))
* **proxy:** reject truncated chat completion streams ([#1833](https://github.com/Soju06/codex-lb/issues/1833)) ([6ba083d](https://github.com/Soju06/codex-lb/commit/6ba083d7df4f82c2d2e6aa08e9a1e1fb47b59faa))
* **proxy:** release the API-key reservation on all exits of the models endpoints ([#1653](https://github.com/Soju06/codex-lb/issues/1653)) ([7007885](https://github.com/Soju06/codex-lb/commit/7007885dad6572e2332739f808528c5b8b4a0857))
* **proxy:** report suppressed duplicate tool-call terminals ([#1706](https://github.com/Soju06/codex-lb/issues/1706)) ([25d6374](https://github.com/Soju06/codex-lb/commit/25d6374a8a671900a6bf4dc89f248e7834efad76))
* **proxy:** retain image reservation recovery ownership ([#1822](https://github.com/Soju06/codex-lb/issues/1822)) ([bd67c64](https://github.com/Soju06/codex-lb/commit/bd67c640012692786f6beddd3d61c67cea759c47))
* **proxy:** route source-owned models off the WebSocket transport ([#1659](https://github.com/Soju06/codex-lb/issues/1659)) ([08b84a9](https://github.com/Soju06/codex-lb/commit/08b84a95ad5d4de88b3ac4ebb37185781a603f81))
* **proxy:** scope backend Codex affinity by thread identity ([#1703](https://github.com/Soju06/codex-lb/issues/1703)) ([35bbb00](https://github.com/Soju06/codex-lb/commit/35bbb006bc2ec76a43273f08f5a29ea150f11f4c))
* **proxy:** separate websocket scope cleanup budget ([#1723](https://github.com/Soju06/codex-lb/issues/1723)) ([fd97cb8](https://github.com/Soju06/codex-lb/commit/fd97cb856970e46a5e6e4265e0064fca4f24fb02))
* **proxy:** settle compact failover before account health ([#1717](https://github.com/Soju06/codex-lb/issues/1717)) ([3093203](https://github.com/Soju06/codex-lb/commit/30932034c3188efbddb33a68e0c438bd5db87db3))
* **proxy:** settle terminal spool append failures ([#1775](https://github.com/Soju06/codex-lb/issues/1775)) ([4e48f35](https://github.com/Soju06/codex-lb/commit/4e48f355b519fb20e16e89a5e5c6b2375bb08161))
* **proxy:** stop abandoning an unresolved inflight session-creation future ([#1644](https://github.com/Soju06/codex-lb/issues/1644)) ([57618c8](https://github.com/Soju06/codex-lb/commit/57618c87528aaaac4fecc4c6ad57dd07fbfa108b))
* **proxy:** sweep idle bridge sessions without request traffic ([#1747](https://github.com/Soju06/codex-lb/issues/1747)) ([3159ebe](https://github.com/Soju06/codex-lb/commit/3159ebedfc48789ee6b9c678c4f48e842a2a3555))
* **proxy:** wait on usage-refresh singleflight without asyncio.shield ([#1897](https://github.com/Soju06/codex-lb/issues/1897)) ([798203f](https://github.com/Soju06/codex-lb/commit/798203ff9d9d8f30a9b53e181d34fc9935ba5444)), closes [#1896](https://github.com/Soju06/codex-lb/issues/1896)
* **quota-planner:** compare warmup reset epochs in UTC ([#1623](https://github.com/Soju06/codex-lb/issues/1623)) ([e4fa3f2](https://github.com/Soju06/codex-lb/commit/e4fa3f273f45ac9eaeafc28047005584c954ef3c))
* **reports:** format full Cost values with grouping separators ([#1814](https://github.com/Soju06/codex-lb/issues/1814)) ([028a75c](https://github.com/Soju06/codex-lb/commit/028a75c33701494834c054718fb58e31d72c4d99))
* **review:** keep Codex review sessions resumable ([#1678](https://github.com/Soju06/codex-lb/issues/1678)) ([e34db2d](https://github.com/Soju06/codex-lb/commit/e34db2d218925f7764e57b0571dcf736d33084da))
* **server:** serve h2c upgrade offers as plain HTTP/1.1 instead of rejecting them ([#1782](https://github.com/Soju06/codex-lb/issues/1782)) ([8d265c3](https://github.com/Soju06/codex-lb/commit/8d265c3f73bda4c2adb7632d888dad5413b1b121))
* **usage:** fence leaked live-usage-ingestor tasks and settle their failures deterministically ([#1783](https://github.com/Soju06/codex-lb/issues/1783)) ([66fd103](https://github.com/Soju06/codex-lb/commit/66fd1033165133e943a5818d75c40bc86e4a6b49))
* **usage:** settle live snapshots after account consolidation ([#1773](https://github.com/Soju06/codex-lb/issues/1773)) ([3f66c28](https://github.com/Soju06/codex-lb/commit/3f66c288a230d6eb73c39b397c558427c21e167f))
* **warmup:** warm paid-to-free transitions ([#1825](https://github.com/Soju06/codex-lb/issues/1825)) ([68892e7](https://github.com/Soju06/codex-lb/commit/68892e7afff21cff8910e2ee5456317eff6e231b))


### Performance Improvements

* **accounts:** bound the account-listing live tail with a 2h fold lag and a 30s summary cache ([#1792](https://github.com/Soju06/codex-lb/issues/1792)) ([c1caa44](https://github.com/Soju06/codex-lb/commit/c1caa4468cdf2f94f9abe675b63e63a13dbdd383))
* **accounts:** make account deletion a fast mark + background batch drain ([#1795](https://github.com/Soju06/codex-lb/issues/1795)) ([d4f9e23](https://github.com/Soju06/codex-lb/commit/d4f9e23cd623d67beee2df153723839e391d44d1))
* **api-keys,proxy:** shape ORM hot-path queries ([#1788](https://github.com/Soju06/codex-lb/issues/1788)) ([7dacb04](https://github.com/Soju06/codex-lb/commit/7dacb04181390b85bd42b335a73e27ad4d90ec2f))
* **api-keys:** skip usage reservations when no limit applies ([#1789](https://github.com/Soju06/codex-lb/issues/1789)) ([8a2d066](https://github.com/Soju06/codex-lb/commit/8a2d0660e2b216a93593757f2fec242e69f92724))
* coalesce same-owner sticky session TTL refresh upserts ([#1790](https://github.com/Soju06/codex-lb/issues/1790)) ([076aab8](https://github.com/Soju06/codex-lb/commit/076aab854ff0b334d77ab2104175d672384065c5))
* **dashboard:** cap projections bulk usage-history read per account ([#1779](https://github.com/Soju06/codex-lb/issues/1779)) ([d4c43ef](https://github.com/Soju06/codex-lb/commit/d4c43ef88f8d4a548fb952a82901ea482995a633))
* **middleware:** convert BaseHTTPMiddleware layers to pure ASGI ([#1787](https://github.com/Soju06/codex-lb/issues/1787)) ([94057cc](https://github.com/Soju06/codex-lb/commit/94057ccf91a7ed9f32eb15dcfa0487c969dc2a83))
* **proxy:** disable permessage-deflate on direct-egress upstream websockets ([#1786](https://github.com/Soju06/codex-lb/issues/1786)) ([2e4a580](https://github.com/Soju06/codex-lb/commit/2e4a580c1c1834f00b6d4c62598caf1ffd0446ee))
* **proxy:** relay unmodified SSE frames verbatim ([#1785](https://github.com/Soju06/codex-lb/issues/1785)) ([980572e](https://github.com/Soju06/codex-lb/commit/980572eb8ee5ed70acb9edfc5a7a2acc35f46216))
* **proxy:** validate stream payloads only for lifecycle events ([#1784](https://github.com/Soju06/codex-lb/issues/1784)) ([9d9f099](https://github.com/Soju06/codex-lb/commit/9d9f099197326f37eea4042e27c5b09606f99043))


### Documentation

* **dashboard:** clarify routing, sticky affinity, quota thresholds, warm-up, and eligibility copy ([#1781](https://github.com/Soju06/codex-lb/issues/1781)) ([6ff22e0](https://github.com/Soju06/codex-lb/commit/6ff22e0e528fb7bdd6c69c059178681254b143af))
* **openspec:** archive 90 landed changes and sync their specs ([#1713](https://github.com/Soju06/codex-lb/issues/1713)) ([c3f0c56](https://github.com/Soju06/codex-lb/commit/c3f0c568cb4dda4547f5d765951ba0748e7c923a))
* **openspec:** archive landed performance and reliability changes ([#1694](https://github.com/Soju06/codex-lb/issues/1694)) ([6b3db74](https://github.com/Soju06/codex-lb/commit/6b3db74e7b8a8201f6362e06a7debb517e48db27))
* **proxy:** document cluster-wide account cap partitioning ([#1750](https://github.com/Soju06/codex-lb/issues/1750)) ([560fb50](https://github.com/Soju06/codex-lb/commit/560fb503b3ada0e5a544cd3de3af42b3c5e43ebe))

## [1.23.0](https://github.com/Soju06/codex-lb/compare/v1.22.0...v1.23.0) (2026-08-11)


### Features

* **auth:** enable Auth Guardian by default and cover paused accounts ([#1662](https://github.com/Soju06/codex-lb/issues/1662)) ([ebb0525](https://github.com/Soju06/codex-lb/commit/ebb052505c58c7ce7d7f72bb6ca1831974568874))
* **dashboard:** Add conversation list on dashboard and details dialog ([#1477](https://github.com/Soju06/codex-lb/issues/1477)) ([c539a20](https://github.com/Soju06/codex-lb/commit/c539a200c301e5cdf2cf524dea336e1c40094bbd))
* **helm:** allow Grafana dashboard title overrides ([#1482](https://github.com/Soju06/codex-lb/issues/1482)) ([266fbe2](https://github.com/Soju06/codex-lb/commit/266fbe2adf118651f6723d8bdca814ff2aabc73b))
* **helm:** support creating an application-specific Gateway ([#1462](https://github.com/Soju06/codex-lb/issues/1462)) ([8461203](https://github.com/Soju06/codex-lb/commit/8461203cabece3511bc9259baca5c0711c4d6618))
* **proxy:** add durable capability lineage for reconnect ([#1562](https://github.com/Soju06/codex-lb/issues/1562)) ([151c42c](https://github.com/Soju06/codex-lb/commit/151c42c64810f773080ed58710791b216a8d9b8a))
* **proxy:** congestion-aware per-API-key fair-share stream admission ([#1536](https://github.com/Soju06/codex-lb/issues/1536)) ([0518b93](https://github.com/Soju06/codex-lb/commit/0518b93ab74b8c3d2967125ee24f9e39811a2304))
* **proxy:** support Codex Live Voice sideband ([#1492](https://github.com/Soju06/codex-lb/issues/1492)) ([aa642f3](https://github.com/Soju06/codex-lb/commit/aa642f33c6c9bd83c1aea8e7e8618e1ad2bf50c2))
* **report-ui:** add per-chart visibility filter ([a2adfa0](https://github.com/Soju06/codex-lb/commit/a2adfa0f17fe6ea0c62a34f5a0882559e6e41172))
* **rollups:** permanent hourly usage rollups with raw live-tail reads ([#1478](https://github.com/Soju06/codex-lb/issues/1478)) ([f85fbcb](https://github.com/Soju06/codex-lb/commit/f85fbcbd88330b0fa7600dcc4d66d3a4bbcb0be1))
* **ui:** add iso8601 date display format to settings ([#1671](https://github.com/Soju06/codex-lb/issues/1671)) ([b03d39f](https://github.com/Soju06/codex-lb/commit/b03d39f3d786cf1a2da29199340fa4cfaff0d8e3))
* **ui:** complete zh-CN dashboard translations ([#1436](https://github.com/Soju06/codex-lb/issues/1436)) ([79a42ce](https://github.com/Soju06/codex-lb/commit/79a42ce6d0f408b8d80b6d0bb280a6393bcba5f2))
* **ui:** separate service and usage health status ([#1495](https://github.com/Soju06/codex-lb/issues/1495)) ([6b1f476](https://github.com/Soju06/codex-lb/commit/6b1f4769501d943c031a5246ada4b6eaea91dfde))
* **ui:** warn when request log retention is disabled ([#1496](https://github.com/Soju06/codex-lb/issues/1496)) ([d2dc915](https://github.com/Soju06/codex-lb/commit/d2dc9151890fdc77368a568badd6c331b5496069))


### Bug Fixes

* **api-keys:** make the shutdown flush of last_used_at coalescing lossless ([#1667](https://github.com/Soju06/codex-lb/issues/1667)) ([0fcb6a7](https://github.com/Soju06/codex-lb/commit/0fcb6a7aceeca058e02000a14f92970f9d3a91d5))
* **api-keys:** restore last-used compatibility touch ([#1656](https://github.com/Soju06/codex-lb/issues/1656)) ([3fffc0c](https://github.com/Soju06/codex-lb/commit/3fffc0c1cc4dbc0d4606e5c0bc7d36e3585eaf03))
* **auth:** keep guardian candidates session-safe ([#1669](https://github.com/Soju06/codex-lb/issues/1669)) ([ff2920c](https://github.com/Soju06/codex-lb/commit/ff2920cab1eba62da7c540a1b72b71961553d57d)), closes [#1668](https://github.com/Soju06/codex-lb/issues/1668)
* **auth:** restrict guest access to sensitive request data ([#1497](https://github.com/Soju06/codex-lb/issues/1497)) ([73aa50e](https://github.com/Soju06/codex-lb/commit/73aa50eafe446e542897b6007a5778fdacb9a2ae))
* **cache:** recover invalidation after failed prime ([#1544](https://github.com/Soju06/codex-lb/issues/1544)) ([ba5a283](https://github.com/Soju06/codex-lb/commit/ba5a283ecbeccee626293422287e988eaffcc584))
* **ci:** back off Codex review triggers on usage limits (takeover of [#1560](https://github.com/Soju06/codex-lb/issues/1560)) ([#1631](https://github.com/Soju06/codex-lb/issues/1631)) ([c33bc41](https://github.com/Soju06/codex-lb/commit/c33bc41e9bdc7f1f281d7ea3b2d3fa6d3b522c9a))
* **compact:** elide observed inline images at wire cap ([#1457](https://github.com/Soju06/codex-lb/issues/1457)) ([8d154ec](https://github.com/Soju06/codex-lb/commit/8d154ecb559243b2aedc9fd8c2bd09b400e3c518))
* **cost:** openai updates the terra and luna's cost ([#1553](https://github.com/Soju06/codex-lb/issues/1553)) ([c1d1892](https://github.com/Soju06/codex-lb/commit/c1d18929a689d57f9c908f9615041e58de93ad89))
* **db:** correct PostgreSQL pool budget ([#1519](https://github.com/Soju06/codex-lb/issues/1519)) ([68a2bc1](https://github.com/Soju06/codex-lb/commit/68a2bc14fe3e2932208d1e8996931da427ce7ec4))
* **db:** handle percent-encoded SQLite URLs on Windows (takeover of [#1295](https://github.com/Soju06/codex-lb/issues/1295)) ([#1597](https://github.com/Soju06/codex-lb/issues/1597)) ([e5dbd9a](https://github.com/Soju06/codex-lb/commit/e5dbd9ac824553c5ed05f5e4fad0e8a3f67ff9b8))
* **db:** keep api-key reservation accounting at full durability ([#1665](https://github.com/Soju06/codex-lb/issues/1665)) ([5b81f2d](https://github.com/Soju06/codex-lb/commit/5b81f2d75dbbdf7c1656373a6ba14a5b2bde6a07))
* **db:** release SQLite handles before file mutations ([#1526](https://github.com/Soju06/codex-lb/issues/1526)) ([58c5eaf](https://github.com/Soju06/codex-lb/commit/58c5eaff2d8843745c798b8e3a821f9c3cc62af1))
* **fleet:** expose quota snapshot refresh timestamp ([#1640](https://github.com/Soju06/codex-lb/issues/1640)) ([006eff9](https://github.com/Soju06/codex-lb/commit/006eff937da6e537f8acc70023f195eb929c0fb7))
* **helm:** calculate aggregate 5xx error rate ([#1522](https://github.com/Soju06/codex-lb/issues/1522)) ([b883d69](https://github.com/Soju06/codex-lb/commit/b883d69dc6e2123a08ec84b9ea992adf30d2b28e))
* **http-bridge:** stabilize silent and clean-close recovery ([#1394](https://github.com/Soju06/codex-lb/issues/1394)) ([a66f793](https://github.com/Soju06/codex-lb/commit/a66f79370ff59a7931dced6b70213f5bd2b531ca))
* **http-bridge:** wait before retrying model capacity ([#1395](https://github.com/Soju06/codex-lb/issues/1395)) ([448b239](https://github.com/Soju06/codex-lb/commit/448b239c4db8170fc8c559fbe27f57f2ccfb9874))
* **proxy-responses:** tolerate structured content type values ([#1566](https://github.com/Soju06/codex-lb/issues/1566)) ([8600a60](https://github.com/Soju06/codex-lb/commit/8600a60ea661bc3c8c7dfae11e3678a3a72a266c))
* **proxy:** attribute bridge failure fan-out request logs to each request's API key ([#1540](https://github.com/Soju06/codex-lb/issues/1540)) ([3fe0d6f](https://github.com/Soju06/codex-lb/commit/3fe0d6f286019a0505783d803db9a1d8cdf6b307))
* **proxy:** attribute websocket request kind per turn ([#1602](https://github.com/Soju06/codex-lb/issues/1602)) ([e3bc442](https://github.com/Soju06/codex-lb/commit/e3bc4420ada76edd515619a5976deb6da14344e4))
* **proxy:** bound upstream streams that never send response headers ([#1611](https://github.com/Soju06/codex-lb/issues/1611)) ([af5051f](https://github.com/Soju06/codex-lb/commit/af5051f871fef7f87d8da499f29e9a61a36d36d4))
* **proxy:** classify tool-search missing-tool-output rejections ([#1531](https://github.com/Soju06/codex-lb/issues/1531)) ([7739648](https://github.com/Soju06/codex-lb/commit/773964875b3f892aa1790db665698171c7d1774d)), closes [#1168](https://github.com/Soju06/codex-lb/issues/1168)
* **proxy:** clear durable bridge anchor after stuck eventless timeout ([#1563](https://github.com/Soju06/codex-lb/issues/1563)) ([4c04e53](https://github.com/Soju06/codex-lb/commit/4c04e538b86dfbe4fdd32f3360200d92e93529e3))
* **proxy:** complete Codex compaction SSE lifecycle ([#1634](https://github.com/Soju06/codex-lb/issues/1634)) ([7f91b91](https://github.com/Soju06/codex-lb/commit/7f91b91f0a6c14cd6a8ee903f40da3e5da5c593d))
* **proxy:** detect stalled upstream websockets ([#1579](https://github.com/Soju06/codex-lb/issues/1579)) ([a0a977a](https://github.com/Soju06/codex-lb/commit/a0a977a6f53b42aecec83c29395bb543f194750e))
* **proxy:** drain active WebSocket turns on shutdown ([#1520](https://github.com/Soju06/codex-lb/issues/1520)) ([66b9196](https://github.com/Soju06/codex-lb/commit/66b9196d188ef85843b24fa1a26067057c075c83))
* **proxy:** extend websocket stream budget ([#1353](https://github.com/Soju06/codex-lb/issues/1353)) ([de2c5fc](https://github.com/Soju06/codex-lb/commit/de2c5fc09ef54c22dec3664c292812c3e8af1846))
* **proxy:** fail over dead account proxy routes before upstream dispatch ([#1542](https://github.com/Soju06/codex-lb/issues/1542)) ([e9a9e8a](https://github.com/Soju06/codex-lb/commit/e9a9e8a8bc1d4e3b40a6064950c8d923a7fa79c1))
* **proxy:** fail over stuck HTTP bridge owner requests to a fresh account ([#1401](https://github.com/Soju06/codex-lb/issues/1401)) ([f2f8f91](https://github.com/Soju06/codex-lb/commit/f2f8f916ab882a120b3abf406157f44c12b58cc5))
* **proxy:** keep upstream request-shape rejections account neutral ([#1532](https://github.com/Soju06/codex-lb/issues/1532)) ([24d12f2](https://github.com/Soju06/codex-lb/commit/24d12f28ed5d95a552fcca15115d654e1ab0c411))
* **proxy:** never inject a cross-account previous_response_id anchor (takeover of [#1274](https://github.com/Soju06/codex-lb/issues/1274)) ([#1638](https://github.com/Soju06/codex-lb/issues/1638)) ([6839705](https://github.com/Soju06/codex-lb/commit/68397054f58bf20e61e14263ee881c1b2532c7b9))
* **proxy:** normalize timestamptz lease expiry in durable lease liveness check ([#1673](https://github.com/Soju06/codex-lb/issues/1673)) ([7913ff9](https://github.com/Soju06/codex-lb/commit/7913ff920d2c7eed85394581a427196df8d47865))
* **proxy:** preserve developer-interleaved fresh resends ([#1537](https://github.com/Soju06/codex-lb/issues/1537)) ([201281b](https://github.com/Soju06/codex-lb/commit/201281b55a2b6fb6473214d69650933d27b58faa))
* **proxy:** preserve fresh bridge full resends ([#1486](https://github.com/Soju06/codex-lb/issues/1486)) ([b5a515f](https://github.com/Soju06/codex-lb/commit/b5a515f0d28cd3e3f67a68e7b8ed21dd8f5c7ccf))
* **proxy:** preserve terminal delivery across detach ([#1527](https://github.com/Soju06/codex-lb/issues/1527)) ([4694a5c](https://github.com/Soju06/codex-lb/commit/4694a5cd43d8c063996c680a38f8c23eb4e6a4f2))
* **proxy:** preserve websocket connect errors ([#1517](https://github.com/Soju06/codex-lb/issues/1517)) ([2ba5f9a](https://github.com/Soju06/codex-lb/commit/2ba5f9a65d00dcce8ff0c6505d0484e6574b8c24))
* **proxy:** purge stale hard codex_session mappings pinned to a durably unavailable owner ([#1417](https://github.com/Soju06/codex-lb/issues/1417)) ([b1d27bc](https://github.com/Soju06/codex-lb/commit/b1d27bc62808427b67ffea547a6a89a0d034f26e))
* **proxy:** quarantine silent HTTP bridge sessions (takeover of [#1405](https://github.com/Soju06/codex-lb/issues/1405)) ([#1630](https://github.com/Soju06/codex-lb/issues/1630)) ([3aabe99](https://github.com/Soju06/codex-lb/commit/3aabe99811d67bbd59f1b8ce6a788ad798c597c3))
* **proxy:** reconcile durable full resend owner ([#1599](https://github.com/Soju06/codex-lb/issues/1599)) ([e959326](https://github.com/Soju06/codex-lb/commit/e9593266092f44164920787ec9d19bf5c9d67f10))
* **proxy:** recover dead durable bridge anchors fast ([#1625](https://github.com/Soju06/codex-lb/issues/1625)) ([85f1ee4](https://github.com/Soju06/codex-lb/commit/85f1ee4b40a56beb6ddb5d96a570073169bfa8f4))
* **proxy:** release idle bridge sessions' account stream leases ([#1476](https://github.com/Soju06/codex-lb/issues/1476)) ([9349040](https://github.com/Soju06/codex-lb/commit/934904045837a1c23fc260b2fb38927040f7e6d3))
* **proxy:** report eligible pool usage exhaustion as 429 ([#1541](https://github.com/Soju06/codex-lb/issues/1541)) ([897ae15](https://github.com/Soju06/codex-lb/commit/897ae156cfd3254b2cd85e148afcb6275cd4bdf1))
* **proxy:** retry detached API key release ([#1545](https://github.com/Soju06/codex-lb/issues/1545)) ([35e09f6](https://github.com/Soju06/codex-lb/commit/35e09f68ad6700c5d7e44636aceca24bd948cf72))
* **proxy:** sequence synthetic Responses failures ([#1479](https://github.com/Soju06/codex-lb/issues/1479)) ([6f6af9b](https://github.com/Soju06/codex-lb/commit/6f6af9b3a6862d0bc239183b68edbe2cb6439864))
* **proxy:** sequence websocket health after settlement ([#1558](https://github.com/Soju06/codex-lb/issues/1558)) ([d77011b](https://github.com/Soju06/codex-lb/commit/d77011b1882c3150514eb9a8c0f5508775cb2222))
* **proxy:** settle reservations when terminal bookkeeping aborts ([#1600](https://github.com/Soju06/codex-lb/issues/1600)) ([ce7b586](https://github.com/Soju06/codex-lb/commit/ce7b586900148027c585c7dbacdda42aeafacb0e)), closes [#1594](https://github.com/Soju06/codex-lb/issues/1594)
* **proxy:** spill unanchored forks on account caps ([#1499](https://github.com/Soju06/codex-lb/issues/1499)) ([0284251](https://github.com/Soju06/codex-lb/commit/0284251be49f29e473c4a09c3f8de5415b3b16f8))
* **proxy:** strip replayed tool call namespaces ([#1578](https://github.com/Soju06/codex-lb/issues/1578)) ([7c456df](https://github.com/Soju06/codex-lb/commit/7c456df732cd3daad06e39d086ee988b136c46b5))
* **proxy:** surface forwarded compact settlement failures ([#1561](https://github.com/Soju06/codex-lb/issues/1561)) ([2176b14](https://github.com/Soju06/codex-lb/commit/2176b1499e4d7e4243b47e38e7d06c2d0dec7de3))
* **quota:** release reservations on header failure ([#1559](https://github.com/Soju06/codex-lb/issues/1559)) ([783665b](https://github.com/Soju06/codex-lb/commit/783665b958f62cb8b39c5c74dd977774bde85189))
* **quota:** warm free monthly resets ([#1504](https://github.com/Soju06/codex-lb/issues/1504)) ([dc9f9d7](https://github.com/Soju06/codex-lb/commit/dc9f9d71e407277dafbc9f2a6eab8bc2fb402261))
* **reports:** use local days for daily averages ([#1525](https://github.com/Soju06/codex-lb/issues/1525)) ([eefce19](https://github.com/Soju06/codex-lb/commit/eefce19d63982f9b5138fb8893a6ba00a3a05a68))
* **usage:** confirm workspace-less paid to free plan downgrades ([#1491](https://github.com/Soju06/codex-lb/issues/1491)) ([927a3c0](https://github.com/Soju06/codex-lb/commit/927a3c058d261865f6f34d8341a80d1adb1c6f90))
* **usage:** keep the covering read path effective on append-heavy usage_history ([#1666](https://github.com/Soju06/codex-lb/issues/1666)) ([967114d](https://github.com/Soju06/codex-lb/commit/967114da2aade00e17a725cc2a3db9e5875cd542))


### Performance Improvements

* **api-keys:** coalesce last_used_at writes behind a periodic flush ([#1627](https://github.com/Soju06/codex-lb/issues/1627)) ([8466703](https://github.com/Soju06/codex-lb/commit/8466703b388d96d2b464c84b374bab33976ad079))
* **dashboard:** bound projection history fetch per account ([#1613](https://github.com/Soju06/codex-lb/issues/1613)) ([09e1b5c](https://github.com/Soju06/codex-lb/commit/09e1b5cd54329ade11a9a313314d3f90dc8079be))
* **dashboard:** serve conversation metrics from an hourly presence rollup ([#1616](https://github.com/Soju06/codex-lb/issues/1616)) ([80df35a](https://github.com/Soju06/codex-lb/commit/80df35adebc07bd7e299cca73d64f44125329aa7))
* **db:** relax commit durability for telemetry writes on PostgreSQL ([#1628](https://github.com/Soju06/codex-lb/issues/1628)) ([7c799cf](https://github.com/Soju06/codex-lb/commit/7c799cff6bbd77a49205f91b4461dd9bb27b67cf))
* **request-logs:** serve listing totals from the demand rollup plus raw tail ([#1615](https://github.com/Soju06/codex-lb/issues/1615)) ([778c533](https://github.com/Soju06/codex-lb/commit/778c533fea403240ea30e2a03dbbe305f924e991))
* **usage:** cover the projections bulk history fetch with an index-only path ([#1629](https://github.com/Soju06/codex-lb/issues/1629)) ([410bfae](https://github.com/Soju06/codex-lb/commit/410bfaea8022ef2dd32a0305d700e2fbe64eb924))
* **usage:** probe additional-usage latest reads instead of DISTINCT ON scans ([#1614](https://github.com/Soju06/codex-lb/issues/1614)) ([54881d2](https://github.com/Soju06/codex-lb/commit/54881d2cfd783674bf0fc5eb1b6e35149f359920))


### Documentation

* add README hero banner image ([#1516](https://github.com/Soju06/codex-lb/issues/1516)) ([e9273d2](https://github.com/Soju06/codex-lb/commit/e9273d209798a787eb58c9f24f8d0d643e381259))
* **contributing:** require beta soak before stable releases ([#1469](https://github.com/Soju06/codex-lb/issues/1469)) ([3e9e36a](https://github.com/Soju06/codex-lb/commit/3e9e36aaee059d5824e9ba9bcb3897d0ce23dc3a))
* **contributors:** add joschi655 (missed by admin merge of [#1611](https://github.com/Soju06/codex-lb/issues/1611)) ([#1617](https://github.com/Soju06/codex-lb/issues/1617)) ([d276a4d](https://github.com/Soju06/codex-lb/commit/d276a4db2550592f245ea636a627d7623c11ae2b))
* **contributors:** add lkraider, ret2basic, and yeongjun-cigro ([#1596](https://github.com/Soju06/codex-lb/issues/1596)) ([a1599da](https://github.com/Soju06/codex-lb/commit/a1599dab482c01d85cbb70a74c27026888cc825c))
* **contributors:** restore chronological contributor order ([#1518](https://github.com/Soju06/codex-lb/issues/1518)) ([b91d9bb](https://github.com/Soju06/codex-lb/commit/b91d9bb8768edbfda6d232a4bc2fa013053519fc))
* **openspec:** canonical-code signal for Codex WebSocket stale-anchor recovery ([#1529](https://github.com/Soju06/codex-lb/issues/1529)) ([#1550](https://github.com/Soju06/codex-lb/issues/1550)) ([0095b6e](https://github.com/Soju06/codex-lb/commit/0095b6ea68618328b7d93008854e6e1d39114ad6))
* **openspec:** fix strict requirement line formatting ([#1637](https://github.com/Soju06/codex-lb/issues/1637)) ([a66da90](https://github.com/Soju06/codex-lb/commit/a66da90f843d1851988326b5fe1c24ba76f4706f))

## [1.22.0](https://github.com/Soju06/codex-lb/compare/v1.21.0...v1.22.0) (2026-07-24)


### Features

* **accounts:** add reset-credit controls and auto redeem ([#1358](https://github.com/Soju06/codex-lb/issues/1358)) ([1c985d0](https://github.com/Soju06/codex-lb/commit/1c985d0ff734d4b00c25624f3d98fc9575769266))
* **conversation:** implementation on conversation grouping on Opencode + Codex ([#1453](https://github.com/Soju06/codex-lb/issues/1453)) ([be363d3](https://github.com/Soju06/codex-lb/commit/be363d3a46af245c973d07b33f777852f368ad07))
* **dashboard:** group advanced navigation and settings behind progressive disclosure ([#1339](https://github.com/Soju06/codex-lb/issues/1339)) ([0c2283e](https://github.com/Soju06/codex-lb/commit/0c2283eee0d732350d0704c2f91f33d082849b3b))
* **helm:** make ExternalSecret remote refs configurable ([#1455](https://github.com/Soju06/codex-lb/issues/1455)) ([1c91cb7](https://github.com/Soju06/codex-lb/commit/1c91cb7c2c6f009e59212a3a7aeefaf5002ce380))
* **helm:** support Gateway API rule filters ([#1459](https://github.com/Soju06/codex-lb/issues/1459)) ([acd50d1](https://github.com/Soju06/codex-lb/commit/acd50d1dd97fc459415f4588d7f5c5abc739b925))
* **model-sources:** report upstream generation timings ([#1319](https://github.com/Soju06/codex-lb/issues/1319)) ([1ebd195](https://github.com/Soju06/codex-lb/commit/1ebd195daed487959cb1d23cec04dbce081e2a89))
* **proxy:** add stale-anchor diagnostics ([#1225](https://github.com/Soju06/codex-lb/issues/1225)) ([4720e0e](https://github.com/Soju06/codex-lb/commit/4720e0ecf1800237539fa7b9113873544e8898e2))
* **settings:** manage data retention from the dashboard ([#1364](https://github.com/Soju06/codex-lb/issues/1364)) ([cacc6c3](https://github.com/Soju06/codex-lb/commit/cacc6c367cda9ee91bf9eba71fb04cd9907e6400))
* **ui:** add Korean dashboard locale ([#1375](https://github.com/Soju06/codex-lb/issues/1375)) ([ccaa4aa](https://github.com/Soju06/codex-lb/commit/ccaa4aa35aa46e2eb7fe439ae5e96fb3e3fdacff))
* **ui:** header brand back to /dashboard on click ([#1452](https://github.com/Soju06/codex-lb/issues/1452)) ([dca802d](https://github.com/Soju06/codex-lb/commit/dca802dcca724d753cd46849883bccb99105af79))


### Bug Fixes

* **api-keys:** reject duplicate limit rules on create ([#1312](https://github.com/Soju06/codex-lb/issues/1312)) ([31f7aac](https://github.com/Soju06/codex-lb/commit/31f7aac61bc55768bbb3ab1bbf819b21b7f5d368))
* **api:** give thread-goal GET/POST distinct operationIds ([#1398](https://github.com/Soju06/codex-lb/issues/1398)) ([3b97766](https://github.com/Soju06/codex-lb/commit/3b97766972ef48e70eedf1a61db6fd4477d22502))
* **auth:** require trusted-proxy identity consensus ([#1380](https://github.com/Soju06/codex-lb/issues/1380)) ([b3a5c2a](https://github.com/Soju06/codex-lb/commit/b3a5c2a911447e6d8207189f67269d9452f8b5d9))
* **balancer:** decorrelate round-robin tie-breaking across replicas ([#1327](https://github.com/Soju06/codex-lb/issues/1327)) ([fd529b2](https://github.com/Soju06/codex-lb/commit/fd529b21269328c88a3e8291858cccb1c27d93ff))
* **balancer:** recover probing accounts ([#1376](https://github.com/Soju06/codex-lb/issues/1376)) ([fe93776](https://github.com/Soju06/codex-lb/commit/fe93776c39efb63a6f0901937198ed2896f9677d))
* **balancer:** reject implausible rate-limit resets ([#1374](https://github.com/Soju06/codex-lb/issues/1374)) ([aea1e6f](https://github.com/Soju06/codex-lb/commit/aea1e6f58e3961dbca6c2380d5473cf2a965dbb6))
* **ci:** run ruff from the locked environment ([#1465](https://github.com/Soju06/codex-lb/issues/1465)) ([d52521a](https://github.com/Soju06/codex-lb/commit/d52521a98480a0e203243563a516576714113738))
* **cli:** reject out-of-range server port before startup ([#1400](https://github.com/Soju06/codex-lb/issues/1400)) ([ec7aadb](https://github.com/Soju06/codex-lb/commit/ec7aadb3867aacee1927b096f04c49213624b307))
* **compact:** preserve historical side-effect anchors ([f76469f](https://github.com/Soju06/codex-lb/commit/f76469f1d64b13cafea3f825f2ece605defcd120))
* **config:** reject empty trusted proxy CIDRs ([#1379](https://github.com/Soju06/codex-lb/issues/1379)) ([e5b101f](https://github.com/Soju06/codex-lb/commit/e5b101f20299d02637b9a66866c2e5bfc61edb03))
* **dashboard:** keep overview visible when request logs fail ([#1397](https://github.com/Soju06/codex-lb/issues/1397)) ([603d181](https://github.com/Soju06/codex-lb/commit/603d1813a45e28bbeadc0247b033df8fe563173e))
* **db:** pin asyncpg sessions to UTC ([#1352](https://github.com/Soju06/codex-lb/issues/1352)) ([977b991](https://github.com/Soju06/codex-lb/commit/977b991b69f7e21ae2768e5be30e1bd127b0f6a2))
* **db:** reject empty migration database URL ([#1399](https://github.com/Soju06/codex-lb/issues/1399)) ([f527dee](https://github.com/Soju06/codex-lb/commit/f527dee729cc66513009a515f1ed387d95c382c8))
* **docker:** preserve runtime readability for owner-only build files ([#1373](https://github.com/Soju06/codex-lb/issues/1373)) ([cf5db08](https://github.com/Soju06/codex-lb/commit/cf5db08042ed66724593dfcf5be66740b2c43e79))
* **models:** complete required Codex catalog fields ([#1299](https://github.com/Soju06/codex-lb/issues/1299)) ([a97bcc2](https://github.com/Soju06/codex-lb/commit/a97bcc26bc7a0a34a331f2f9bb9ae13d5602fd08))
* **oauth:** persist dashboard OAuth flow state for multi-replica ([#1329](https://github.com/Soju06/codex-lb/issues/1329)) ([8e2ee2d](https://github.com/Soju06/codex-lb/commit/8e2ee2d390dae4b4afd5dd61775fd7c8d29cc795))
* **observability:** anchor TTFT to the attempt, expose queue wait as a dashboard trend ([#1333](https://github.com/Soju06/codex-lb/issues/1333)) ([f79f093](https://github.com/Soju06/codex-lb/commit/f79f0935b6224b892467d26fea2705d737315724))
* **observability:** improve TTFT and TPS accuracy ([#1325](https://github.com/Soju06/codex-lb/issues/1325)) ([bc8d0fa](https://github.com/Soju06/codex-lb/commit/bc8d0fa335d9c8fea4c611b932c2677ce1146236))
* **proxy-responses:** normalize Lite reasoning context ([#1431](https://github.com/Soju06/codex-lb/issues/1431)) ([c93e803](https://github.com/Soju06/codex-lb/commit/c93e803dc390b7aa29e606785e73f03c4b52de2c))
* **proxy:** bound raw HTTP request ingress ([#1440](https://github.com/Soju06/codex-lb/issues/1440)) ([453c1e6](https://github.com/Soju06/codex-lb/commit/453c1e6d83f1e94bcdcff4c6014721b3632c89bd))
* **proxy:** dedup and cap oversized response.create dumps ([#1366](https://github.com/Soju06/codex-lb/issues/1366)) ([d0f5b08](https://github.com/Soju06/codex-lb/commit/d0f5b084c4a40eb8fddf838730fa43c4bbad245e))
* **proxy:** forward Codex standalone web search ([#1232](https://github.com/Soju06/codex-lb/issues/1232)) ([667cdab](https://github.com/Soju06/codex-lb/commit/667cdab568aa684279dca031171ffb291680ea50))
* **proxy:** harden compact continuity recovery ([c1c3f31](https://github.com/Soju06/codex-lb/commit/c1c3f31d47ff7241d226efbea88ed8d6550a8fe1))
* **proxy:** ignore API-key-enforced service tier a model never advertises ([#1438](https://github.com/Soju06/codex-lb/issues/1438)) ([e04226b](https://github.com/Soju06/codex-lb/commit/e04226b4324fed4bf3f78514977292071356f51f))
* **proxy:** preserve encrypted compaction item ids ([#1316](https://github.com/Soju06/codex-lb/issues/1316)) ([9b79dba](https://github.com/Soju06/codex-lb/commit/9b79dba596c559319fb67fd06f640e52b9fc5149))
* **proxy:** preserve HTTP bridge model-transition forks ([#1356](https://github.com/Soju06/codex-lb/issues/1356)) ([153bbc5](https://github.com/Soju06/codex-lb/commit/153bbc50504632b44986d3a47c73acd3ee7a9062))
* **proxy:** purge stale durable bridge rows on startup ([#1310](https://github.com/Soju06/codex-lb/issues/1310)) ([9b40f74](https://github.com/Soju06/codex-lb/commit/9b40f746262b895c7f2b94d3afc17266f75b76ce))
* **proxy:** record early downstream cancellations ([#1324](https://github.com/Soju06/codex-lb/issues/1324)) ([1089ab5](https://github.com/Soju06/codex-lb/commit/1089ab5dae24a507b1c512301180997b37cc280e))
* **proxy:** recover from host network changes ([#1234](https://github.com/Soju06/codex-lb/issues/1234)) ([c2814b6](https://github.com/Soju06/codex-lb/commit/c2814b673a0ac742038775d3f91a3c4f9ab99bf6))
* **proxy:** recover idle Codex Desktop bridge ([#1439](https://github.com/Soju06/codex-lb/issues/1439)) ([b49f25a](https://github.com/Soju06/codex-lb/commit/b49f25a76f7b15823eddceb1b18a51df61d0c7fc))
* **proxy:** recover sequenced Codex prewarms ([#1359](https://github.com/Soju06/codex-lb/issues/1359)) ([c9dac81](https://github.com/Soju06/codex-lb/commit/c9dac811665a1eabc4c286f02c140f89a645f72a))
* **proxy:** recover stale response-create gates ([#1296](https://github.com/Soju06/codex-lb/issues/1296)) ([fb5a573](https://github.com/Soju06/codex-lb/commit/fb5a573ccad0cd364a53e2c5c6ef52558a618d45))
* **proxy:** recover verified responses after owner loss ([#1437](https://github.com/Soju06/codex-lb/issues/1437)) ([e6270f3](https://github.com/Soju06/codex-lb/commit/e6270f3ff6140d1f2c09bbd7820487f398de6fd2))
* **proxy:** reject unsupported multi-worker-per-instance for shared per-account caps ([#1328](https://github.com/Soju06/codex-lb/issues/1328)) ([2e10405](https://github.com/Soju06/codex-lb/commit/2e10405acb31ee67f6da73b6f0b8ec4d86e1a1d2))
* **proxy:** release pending websocket stream leases on disconnect ([#1282](https://github.com/Soju06/codex-lb/issues/1282)) ([f06173e](https://github.com/Soju06/codex-lb/commit/f06173e779b17a7e1fed5b14a24db867fd059caf)), closes [#1281](https://github.com/Soju06/codex-lb/issues/1281)
* **proxy:** retry server_is_overloaded responses ([#1315](https://github.com/Soju06/codex-lb/issues/1315)) ([93383a7](https://github.com/Soju06/codex-lb/commit/93383a725a14cab21aae414963763b8ab6e18cb0))
* **proxy:** retry stale per-account model rejections ([#1321](https://github.com/Soju06/codex-lb/issues/1321)) ([edc486a](https://github.com/Soju06/codex-lb/commit/edc486ab2b6b4cf1938eb0dba5f176c86df9eaa6))
* **proxy:** retry upstream model capacity errors ([#1385](https://github.com/Soju06/codex-lb/issues/1385)) ([63bfcdc](https://github.com/Soju06/codex-lb/commit/63bfcdc8c04c90d18f497062960bb4349173b957))
* **proxy:** route Spark using fresh per-account quota evidence ([#1248](https://github.com/Soju06/codex-lb/issues/1248)) ([1471475](https://github.com/Soju06/codex-lb/commit/14714750092f2d73158f3ba533c446d20885aa88))
* **proxy:** serialize shared-session rate-limit reads ([#1432](https://github.com/Soju06/codex-lb/issues/1432)) ([539c4a2](https://github.com/Soju06/codex-lb/commit/539c4a2a37e77aa57ce9d2d3348cd030acfca140))
* **proxy:** settle API-key reservation before budget-exhausted compact preflight raises ([#1332](https://github.com/Soju06/codex-lb/issues/1332)) ([fe625bf](https://github.com/Soju06/codex-lb/commit/fe625bfb78d8040c664ba2153e1e48275f327be3))
* **proxy:** slim inline images nested in historical tool-call outputs ([#1344](https://github.com/Soju06/codex-lb/issues/1344)) ([a8578d7](https://github.com/Soju06/codex-lb/commit/a8578d780e67b8ce115e8eb1893176a05c67ea79))
* **proxy:** spill bare session affinity under account caps ([#1382](https://github.com/Soju06/codex-lb/issues/1382)) ([5d55191](https://github.com/Soju06/codex-lb/commit/5d5519105362447b40fa529c2ae8131d52720214))
* **reports:** reject inverted date ranges ([#1396](https://github.com/Soju06/codex-lb/issues/1396)) ([f3c6ff9](https://github.com/Soju06/codex-lb/commit/f3c6ff97d5f81bac4813f91e63f298fd0c859395))
* **security:** enforce trusted proxy locality ([#1381](https://github.com/Soju06/codex-lb/issues/1381)) ([d9709cc](https://github.com/Soju06/codex-lb/commit/d9709cc64063f0488f53cfa8ad71801bca82d8b0))
* **security:** harden trusted Forwarded chain resolution ([#1377](https://github.com/Soju06/codex-lb/issues/1377)) ([21313b7](https://github.com/Soju06/codex-lb/commit/21313b74dc6bbb2d711cc4f9ca1a30aec0a5267e))
* **security:** inspect repeated session proxy headers ([#1378](https://github.com/Soju06/codex-lb/issues/1378)) ([dae97cd](https://github.com/Soju06/codex-lb/commit/dae97cde9eb09d8798574cf92b295f23ca9b5eb2))
* **shutdown:** drain audit and fleet tasks ([#1443](https://github.com/Soju06/codex-lb/issues/1443)) ([ec36ef6](https://github.com/Soju06/codex-lb/commit/ec36ef60a617684bc78f68b7f462877557fa8e9f))
* **streaming:** preserve terminal no-replay boundaries ([#1389](https://github.com/Soju06/codex-lb/issues/1389)) ([a4a2215](https://github.com/Soju06/codex-lb/commit/a4a22154c2eba756fb5d4c1426a84f71f81aa95e))
* **uploads:** bound multipart request resources ([#1447](https://github.com/Soju06/codex-lb/issues/1447)) ([6ff5af6](https://github.com/Soju06/codex-lb/commit/6ff5af654af6a43a38ab40a79c7d4568e53003ac))
* **usage:** make weekly-primary remap tiebreak data-aware ([#1391](https://github.com/Soju06/codex-lb/issues/1391)) ([71f31e6](https://github.com/Soju06/codex-lb/commit/71f31e67a09129b0b581a4e2bf829d3b6c165014))
* **usage:** price gpt-5.6 personality models ([#1275](https://github.com/Soju06/codex-lb/issues/1275)) ([bcdc384](https://github.com/Soju06/codex-lb/commit/bcdc3842edfae7931c874e03663c5eab0649ddeb))
* **useragent:** fixing the unexpected category on useragent group ([#1458](https://github.com/Soju06/codex-lb/issues/1458)) ([69b397f](https://github.com/Soju06/codex-lb/commit/69b397f77ecded9a721e9dfd6dc0630fefffc602))


### Performance Improvements

* **automations:** bound run-history query work ([#1451](https://github.com/Soju06/codex-lb/issues/1451)) ([4fbe591](https://github.com/Soju06/codex-lb/commit/4fbe59182ce050b98691ca69fa8d25b16239e829))
* **db:** optimize dashboard hot-path indexes ([#1386](https://github.com/Soju06/codex-lb/issues/1386)) ([1422be6](https://github.com/Soju06/codex-lb/commit/1422be6717987721619bece793e309b95cffd709))
* **proxy:** cache upstream-route resolution per account ([#1283](https://github.com/Soju06/codex-lb/issues/1283)) ([a52c458](https://github.com/Soju06/codex-lb/commit/a52c458b5d8a0f7e33cff4e7b422ae25436331a7))
* **usage:** persist account snapshots transactionally ([#1448](https://github.com/Soju06/codex-lb/issues/1448)) ([10f5357](https://github.com/Soju06/codex-lb/commit/10f5357d1ba2e994825b33e21fe030948012d12e))
* **usage:** scope refresh work to selected account ([#1446](https://github.com/Soju06/codex-lb/issues/1446)) ([eebb757](https://github.com/Soju06/codex-lb/commit/eebb7578beba462f25ef787e703d0b1291c959ec))


### Documentation

* add yshishenya and alchemistkiv as contributors ([#1387](https://github.com/Soju06/codex-lb/issues/1387)) ([3e6ca6e](https://github.com/Soju06/codex-lb/commit/3e6ca6e40e7c3acca6ce19196c7b678d65fe58cc))
* **contributing:** codify simplicity principles and merge gates ([#1336](https://github.com/Soju06/codex-lb/issues/1336)) ([8374f4f](https://github.com/Soju06/codex-lb/commit/8374f4fc3fe2678fceb0dea5686e897764eae044))
* **openspec:** archive accurate-stream-speed-metrics ([#1334](https://github.com/Soju06/codex-lb/issues/1334)) ([43aa394](https://github.com/Soju06/codex-lb/commit/43aa39425c6b9b72978d471f8aea47c46ce070a4))
* **openspec:** archive the settings-reduction changes ([#1368](https://github.com/Soju06/codex-lb/issues/1368)) ([a619afc](https://github.com/Soju06/codex-lb/commit/a619afcb7b998e5a1fc772808593ca4c8e7c7ba4))
* **openspec:** archive the simplicity-effort changes ([#1347](https://github.com/Soju06/codex-lb/issues/1347)) ([8fe0848](https://github.com/Soju06/codex-lb/commit/8fe0848e23368bc58f4dc7be0e3347bac64beb99))
* **readme:** restore the features grid and client logo table ([#1346](https://github.com/Soju06/codex-lb/issues/1346)) ([e47deea](https://github.com/Soju06/codex-lb/commit/e47deeac1c0eff6f73602ff241713885d7ae6fe7))
* **reference:** add generated settings reference with drift guards ([#1369](https://github.com/Soju06/codex-lb/issues/1369)) ([fdf267e](https://github.com/Soju06/codex-lb/commit/fdf267e78f630271ab8d2fe74345832a3ddc06c2))
* **replica:** refresh operations context ([#1445](https://github.com/Soju06/codex-lb/issues/1445)) ([4a1df0a](https://github.com/Soju06/codex-lb/commit/4a1df0a9b3cb2be0d7c7a994a4647352b601108a))
* **site:** add mkdocs documentation site and slim README to quick-start scope ([#1337](https://github.com/Soju06/codex-lb/issues/1337)) ([0705f9f](https://github.com/Soju06/codex-lb/commit/0705f9fd8c747ef3cf4777651d6c2ed29b0f9b45))

## [1.21.0](https://github.com/Soju06/codex-lb/compare/v1.20.1...v1.21.0) (2026-07-15)


### Features

* **accounts:** test bound proxy pools ([#1124](https://github.com/Soju06/codex-lb/issues/1124)) ([5b830e6](https://github.com/Soju06/codex-lb/commit/5b830e66f3a637b3a05a2073b889f068b1997488))
* add openai-compatible model sources ([#1129](https://github.com/Soju06/codex-lb/issues/1129)) ([d345916](https://github.com/Soju06/codex-lb/commit/d34591639ffea2760751fa908d210a60698819a9))
* **automations:** scheduled cycles, grouped runs, and run details UI ([#438](https://github.com/Soju06/codex-lb/issues/438)) ([100f6d5](https://github.com/Soju06/codex-lb/commit/100f6d503e6df021b4f00cc0994f2c7b51008363))
* **balancer:** adapt selection and refresh to absent short-window quotas ([#1267](https://github.com/Soju06/codex-lb/issues/1267)) ([9c1486e](https://github.com/Soju06/codex-lb/commit/9c1486e757348d6ef7a1686d321b4b1e2862a848))
* **ci:** mint a dedicated GitHub App token for codex label sync ([#1302](https://github.com/Soju06/codex-lb/issues/1302)) ([5470a50](https://github.com/Soju06/codex-lb/commit/5470a5006b01ff988747fc367375a1cff563f7bd))
* **dashboard:** hide expired primary windows instead of freezing them ([#1301](https://github.com/Soju06/codex-lb/issues/1301)) ([165aa91](https://github.com/Soju06/codex-lb/commit/165aa912b7baaa63ba59badf5dffa40178b388ca))
* **dashboard:** show request log speed metrics ([#1210](https://github.com/Soju06/codex-lb/issues/1210)) ([3de4dd9](https://github.com/Soju06/codex-lb/commit/3de4dd9352981235de34774cfc628440f5e572d1))
* expose upstream transport observability ([#1096](https://github.com/Soju06/codex-lb/issues/1096)) ([cd01609](https://github.com/Soju06/codex-lb/commit/cd01609b3d85a3661d059820d12552edf1679d77))
* **fleet:** add refresh endpoint ([#1128](https://github.com/Soju06/codex-lb/issues/1128)) ([1d22d6e](https://github.com/Soju06/codex-lb/commit/1d22d6ebd3d81b2340ff85a5c2630fe817c1fd74))
* **frontend:** restore Simplified Chinese i18n ([#995](https://github.com/Soju06/codex-lb/issues/995)) ([4ac2d5c](https://github.com/Soju06/codex-lb/commit/4ac2d5c0212d99382614afdccc1ac4596b0712b1)), closes [#671](https://github.com/Soju06/codex-lb/issues/671) [#780](https://github.com/Soju06/codex-lb/issues/780)
* **images:** add route observability ([#1123](https://github.com/Soju06/codex-lb/issues/1123)) ([8015bb5](https://github.com/Soju06/codex-lb/commit/8015bb5f5ffd9b6a7b5d46f27d807be564af7c4e))
* **metrics:** expose account inflight lease gauge ([#1148](https://github.com/Soju06/codex-lb/issues/1148)) ([23a78bc](https://github.com/Soju06/codex-lb/commit/23a78bc730a0f8ace158316144ac502910166e04))
* **models:** add GPT-5.6 bootstrap catalog with upstream-verified metadata ([#1176](https://github.com/Soju06/codex-lb/issues/1176)) ([64bb2b8](https://github.com/Soju06/codex-lb/commit/64bb2b89e7219feba781a845cd0cd2df8c80de44))
* **models:** replicate leader-refreshed model registry via persisted snapshots ([#1262](https://github.com/Soju06/codex-lb/issues/1262)) ([fa3906b](https://github.com/Soju06/codex-lb/commit/fa3906bc9654282a98bc4c33422c19bef67ba921))
* **planner:** derive phase planning from observed short windows ([#1268](https://github.com/Soju06/codex-lb/issues/1268)) ([7fdbdce](https://github.com/Soju06/codex-lb/commit/7fdbdce33ca7c6732653ae7de44d436376081716))
* **proxy:** add Fast Mode prohibition setting ([#1190](https://github.com/Soju06/codex-lb/issues/1190)) ([cab7ef6](https://github.com/Soju06/codex-lb/commit/cab7ef6f2dc38b36564f563a1fad5d751ea06868))
* **proxy:** add TTFT phase observability ([bdd571f](https://github.com/Soju06/codex-lb/commit/bdd571f01052bdaaf59366e6759d8b2d075169a6))
* **proxy:** configure account concurrency caps ([#1214](https://github.com/Soju06/codex-lb/issues/1214)) ([88807e3](https://github.com/Soju06/codex-lb/commit/88807e3c6c67cacc107ac6ebb6a3255da3c730f3))
* **proxy:** partition account concurrency caps across live replicas ([#1258](https://github.com/Soju06/codex-lb/issues/1258)) ([d4f2544](https://github.com/Soju06/codex-lb/commit/d4f254434c0a60a78a0a6b0fd987646252708243))
* **proxy:** repair account-bound egress routing ([#875](https://github.com/Soju06/codex-lb/issues/875)) ([1bee4ec](https://github.com/Soju06/codex-lb/commit/1bee4ec32413b41a46ea54e9be7eb723b3e3d5e6))
* **replica-ops:** document replica topology contract and land startup guardrails ([#1264](https://github.com/Soju06/codex-lb/issues/1264)) ([e9392f3](https://github.com/Soju06/codex-lb/commit/e9392f3ff9cdf13002fbf7400292aaea3f75d557))
* **request-logs:** record client IP ([#985](https://github.com/Soju06/codex-lb/issues/985)) ([18d006f](https://github.com/Soju06/codex-lb/commit/18d006f6b957d1386ac7cf083e6b889817f81df0))
* **request-ui:** add showing elapsed time to request details ([#1103](https://github.com/Soju06/codex-lb/issues/1103)) ([b1d675d](https://github.com/Soju06/codex-lb/commit/b1d675d2eca2998a248cdd471000a7aaab1591fd))
* **reset-credits:** add banked rate-limit reset credits ([#1053](https://github.com/Soju06/codex-lb/issues/1053)) ([ef1d61b](https://github.com/Soju06/codex-lb/commit/ef1d61bd5b4f4107a6192bcaeca156d60f590fe3))
* **retention:** opt-in pruning for request logs and usage history ([#1240](https://github.com/Soju06/codex-lb/issues/1240)) ([637c7c9](https://github.com/Soju06/codex-lb/commit/637c7c929db6ecbd0674ab8d1b96d81a6a95ff85))
* smart HTTP→upstream transport routing (sticky vs single-shot) ([#1093](https://github.com/Soju06/codex-lb/issues/1093)) ([2e124df](https://github.com/Soju06/codex-lb/commit/2e124df8fb230fec7528d473fdd71bfd2e7e6388))
* **usage-api:** expose configurable usage details ([#832](https://github.com/Soju06/codex-lb/issues/832)) ([244c438](https://github.com/Soju06/codex-lb/commit/244c438c2c1d5fd9338da93ada971e20f7612028))
* **usage:** ingest live rate-limit snapshots from proxied traffic ([#1273](https://github.com/Soju06/codex-lb/issues/1273)) ([75e7c2b](https://github.com/Soju06/codex-lb/commit/75e7c2ba8cd9ff751bf269645b5a35bbfc6f60fe))
* **usage:** support Codex usage reset credits ([#1105](https://github.com/Soju06/codex-lb/issues/1105)) ([12b9096](https://github.com/Soju06/codex-lb/commit/12b9096196d9361b857b3dc7cfe81b5964de44a8))
* **warmup:** add staggered idle limit prestart ([#905](https://github.com/Soju06/codex-lb/issues/905)) ([39cf659](https://github.com/Soju06/codex-lb/commit/39cf659009fbb43cc7567d71bb94fa230a5169ff))


### Bug Fixes

* **account-ui:** expand account list on tall viewports ([#1195](https://github.com/Soju06/codex-lb/issues/1195)) ([d5cef8b](https://github.com/Soju06/codex-lb/commit/d5cef8b5b4f07ea9e5139ffe56c6732a2a30b626))
* **account-ui:** fix overflow on account list page ([#1149](https://github.com/Soju06/codex-lb/issues/1149)) ([fb3698d](https://github.com/Soju06/codex-lb/commit/fb3698d4c2f23fde555d52d0be78a3f8eb26a81a))
* **accounts:** serialize cross-replica token refresh with per-account DB claims ([#1254](https://github.com/Soju06/codex-lb/issues/1254)) ([b5f0541](https://github.com/Soju06/codex-lb/commit/b5f0541a8241434f976c70222d63eab4ce9b77b9))
* **accounts:** sync free-to-paid plan upgrades ([#1217](https://github.com/Soju06/codex-lb/issues/1217)) ([57ebc3d](https://github.com/Soju06/codex-lb/commit/57ebc3dc5dd725066d9fb33e5b11556f47bffa17))
* **automation:** fall back to github.token when label sync hits rate limits ([#1272](https://github.com/Soju06/codex-lb/issues/1272)) ([3ce5ba6](https://github.com/Soju06/codex-lb/commit/3ce5ba698a62a1b6eb11b7b688575ff844e06dfb))
* **balancer:** persist rate-limit cooldowns so peer replicas honor them ([#1261](https://github.com/Soju06/codex-lb/issues/1261)) ([991be81](https://github.com/Soju06/codex-lb/commit/991be817c3895840a20a770151eb862822b73f88))
* **caching:** extend cross-replica cache invalidation bus to routing, selection, and settings caches ([#1255](https://github.com/Soju06/codex-lb/issues/1255)) ([b7bf87c](https://github.com/Soju06/codex-lb/commit/b7bf87cf212db78d07e67dca3e43f2af3170b584))
* **ci:** ignore stale and resolved Codex inline findings ([#981](https://github.com/Soju06/codex-lb/issues/981)) ([384e9b5](https://github.com/Soju06/codex-lb/commit/384e9b5aae16dbf59f28eb94ddec3ad640db0f34))
* **ci:** ignore superseded same-head check suites ([#1170](https://github.com/Soju06/codex-lb/issues/1170)) ([b0f5ea8](https://github.com/Soju06/codex-lb/commit/b0f5ea8b03a6b7685d281d74350a22377e05d72e))
* **ci:** keep manual rerun attempts authoritative ([#1216](https://github.com/Soju06/codex-lb/issues/1216)) ([87b590a](https://github.com/Soju06/codex-lb/commit/87b590a54a3746767072502a2695b0c278d2f5a4))
* **dashboard-auth:** harden local session ttl ([#1137](https://github.com/Soju06/codex-lb/issues/1137)) ([6fe3b3f](https://github.com/Soju06/codex-lb/commit/6fe3b3f1a4df80e68bc4eb383edf3df2663bdcbb))
* **dashboard:** correct weekly credits pace display ([#955](https://github.com/Soju06/codex-lb/issues/955)) ([30b3631](https://github.com/Soju06/codex-lb/commit/30b36317e6332b587a3a9202b5f0ed8248bf1018))
* **db:** merge post-batch migration heads ([#1116](https://github.com/Soju06/codex-lb/issues/1116)) ([a2290f2](https://github.com/Soju06/codex-lb/commit/a2290f28aae15b1478b9b56a1e7b6bb7c7411f7e))
* **db:** optimize dashboard query hot paths ([#1107](https://github.com/Soju06/codex-lb/issues/1107)) ([1d3f6cc](https://github.com/Soju06/codex-lb/commit/1d3f6ccd3bdc0dfa65af12c2b3e4e1f811e7cea0))
* **db:** prevent SQLite FD retention in background refresh tasks ([#1127](https://github.com/Soju06/codex-lb/issues/1127)) ([b37b7b3](https://github.com/Soju06/codex-lb/commit/b37b7b3d58c9f4ea20414b8e8a76bd453013cde3))
* **db:** serialize startup migrations across replicas ([#1256](https://github.com/Soju06/codex-lb/issues/1256)) ([0a7f354](https://github.com/Soju06/codex-lb/commit/0a7f354d376c0f4c8f93a2902730578e00f889d7))
* **deploy:** repair broken multi-replica deployment artifacts ([#1263](https://github.com/Soju06/codex-lb/issues/1263)) ([2821929](https://github.com/Soju06/codex-lb/commit/28219296f63be34304d0090126bc97afaa768f45))
* **frontend:** persist dashboard account list sort ([#1115](https://github.com/Soju06/codex-lb/issues/1115)) ([04dd331](https://github.com/Soju06/codex-lb/commit/04dd33187120c4aa1c8b4f3f9c3b4f908c4341da)), closes [#1035](https://github.com/Soju06/codex-lb/issues/1035)
* **http-bridge:** clean stale inflight session futures ([#1044](https://github.com/Soju06/codex-lb/issues/1044)) ([ea1109d](https://github.com/Soju06/codex-lb/commit/ea1109da4c3e70d1cedfc69b11475f9819213921))
* list Codex shell-only models in backend catalog ([#1138](https://github.com/Soju06/codex-lb/issues/1138)) ([5316df1](https://github.com/Soju06/codex-lb/commit/5316df16ec15dd1e6a701c9da701a31cd8cd08a9))
* **model-sources:** default Codex catalog context and capability-gated tool filtering ([#1152](https://github.com/Soju06/codex-lb/issues/1152)) ([d02417c](https://github.com/Soju06/codex-lb/commit/d02417c2d193d30c2b08833a7cadd203d9338c42))
* **models:** aggregate service tiers across accounts ([#1106](https://github.com/Soju06/codex-lb/issues/1106)) ([a1831d9](https://github.com/Soju06/codex-lb/commit/a1831d957ffdd8a8e1df9a32da63db356bad7d20))
* **models:** hide unsupported API models ([#887](https://github.com/Soju06/codex-lb/issues/887)) ([c5714ca](https://github.com/Soju06/codex-lb/commit/c5714ca90acabb6fc54d24d1da52cd749cf4e269))
* **models:** retain hidden metadata across partial refreshes ([#1221](https://github.com/Soju06/codex-lb/issues/1221)) ([cf87239](https://github.com/Soju06/codex-lb/commit/cf87239e8870f225c53637901890f529c19b5493))
* **models:** serve the Codex catalog on /v1/models for Codex clients ([#1163](https://github.com/Soju06/codex-lb/issues/1163)) ([a83d6d6](https://github.com/Soju06/codex-lb/commit/a83d6d6f4fc9ca967db63042220ce2f2dfbd73b6))
* **oauth:** isolate reauth by Team seat identity ([#1224](https://github.com/Soju06/codex-lb/issues/1224)) ([64b9f7b](https://github.com/Soju06/codex-lb/commit/64b9f7bfe692b71f170c59b177872ef0554bea90))
* **proxy:** accept large websocket response.create and fail fast with 400 ([#1236](https://github.com/Soju06/codex-lb/issues/1236)) ([02f1784](https://github.com/Soju06/codex-lb/commit/02f1784c53c53e54d2d82ad6e6ce257d3b02df13))
* **proxy:** avoid shielded-future log on startup probe timeout ([#1076](https://github.com/Soju06/codex-lb/issues/1076)) ([21c03ec](https://github.com/Soju06/codex-lb/commit/21c03ec5942032310a87d92af2539475b98755e7)), closes [#976](https://github.com/Soju06/codex-lb/issues/976)
* **proxy:** clarify account stream cap overload ([#1122](https://github.com/Soju06/codex-lb/issues/1122)) ([3cc0db4](https://github.com/Soju06/codex-lb/commit/3cc0db44c6155a9d4b1ac65a0ee20425cb6834e7))
* **proxy:** fallback v1 usage limits to upstream quotas ([#1151](https://github.com/Soju06/codex-lb/issues/1151)) ([cfe6dd6](https://github.com/Soju06/codex-lb/commit/cfe6dd6676809ac866c90f3b2358a876953d6eef))
* **proxy:** fence bridge lease writes, evict fenced-out replicas, purge orphaned ring state ([#1259](https://github.com/Soju06/codex-lb/issues/1259)) ([53f7b46](https://github.com/Soju06/codex-lb/commit/53f7b4633978f6a8b1085e2a9a5215fa91c7e62b))
* **proxy:** harden native Responses Lite continuity ([#1164](https://github.com/Soju06/codex-lb/issues/1164)) ([ffd529b](https://github.com/Soju06/codex-lb/commit/ffd529bbdec1de933f8bbbfcb5b7bc8d3e9d453c))
* **proxy:** hide blank reasoning summary comments ([#1154](https://github.com/Soju06/codex-lb/issues/1154)) ([b62e03d](https://github.com/Soju06/codex-lb/commit/b62e03d0b36d554492d20b2a5745d79e80a06826))
* **proxy:** isolate unanchored parallel bridge requests ([#1169](https://github.com/Soju06/codex-lb/issues/1169)) ([cea5240](https://github.com/Soju06/codex-lb/commit/cea5240a015afdc02552246ce58ee6ba2113842b))
* **proxy:** keep native capacity waits alive ([#1218](https://github.com/Soju06/codex-lb/issues/1218)) ([0b0d43d](https://github.com/Soju06/codex-lb/commit/0b0d43d8296c1d66ede84bd8493a53a1b7fb57ae))
* **proxy:** normalize non-native upstream requests to Codex CLI fingerprint ([#1089](https://github.com/Soju06/codex-lb/issues/1089)) ([8616e48](https://github.com/Soju06/codex-lb/commit/8616e48116ecb56947554d0e888bfeebd4ab0295))
* **proxy:** normalize selected installation metadata ([#1204](https://github.com/Soju06/codex-lb/issues/1204)) ([2d52ffd](https://github.com/Soju06/codex-lb/commit/2d52ffd51214e878740f299f4dcf32920ea6101c))
* **proxy:** oauth blocked when bindings lack route ([#1064](https://github.com/Soju06/codex-lb/issues/1064)) ([1f6b5d9](https://github.com/Soju06/codex-lb/commit/1f6b5d940081376a68b9fb1cdad75acffcae9bb8))
* **proxy:** omit synthesized tools on owner-forward and source egress ([#1203](https://github.com/Soju06/codex-lb/issues/1203)) ([e94e077](https://github.com/Soju06/codex-lb/commit/e94e077bb12e25e8376ff452b69165eb5de7c1d4))
* **proxy:** preserve admitted bridge waiters on upstream close ([#1191](https://github.com/Soju06/codex-lb/issues/1191)) ([03b7778](https://github.com/Soju06/codex-lb/commit/03b777813a03be11f1a0290e4230fbbaf35534f2))
* **proxy:** preserve all non-message system and developer input items ([#1172](https://github.com/Soju06/codex-lb/issues/1172)) ([af6b515](https://github.com/Soju06/codex-lb/commit/af6b515b46e6745ed0d57d044bdc34ed8bce0e0c))
* **proxy:** preserve model_messages in catalog response ([#1178](https://github.com/Soju06/codex-lb/issues/1178)) ([3ccdc32](https://github.com/Soju06/codex-lb/commit/3ccdc327d61fc31123a205f31496e83eae310218))
* **proxy:** preserve multi-agent v2 passthrough ([#1189](https://github.com/Soju06/codex-lb/issues/1189)) ([9bbc5cd](https://github.com/Soju06/codex-lb/commit/9bbc5cd7398fe89c5d567f792cef65988b8f96a6))
* **proxy:** preserve Responses Lite additional tools ([#1161](https://github.com/Soju06/codex-lb/issues/1161)) ([f746a8d](https://github.com/Soju06/codex-lb/commit/f746a8d7f3caed1fe4c2d94a6183dd8bceeff401))
* **proxy:** preserve responses turn-state fidelity ([#1193](https://github.com/Soju06/codex-lb/issues/1193)) ([88540b6](https://github.com/Soju06/codex-lb/commit/88540b6ab89b1f9544a2be22c7dcd9190ba2e1cd))
* **proxy:** preserve websocket incomplete reasons ([#1219](https://github.com/Soju06/codex-lb/issues/1219)) ([b962b35](https://github.com/Soju06/codex-lb/commit/b962b3593167d8d137f13063feaeac77f4744db3))
* **proxy:** preserve websocket reconnect affinity ([#1220](https://github.com/Soju06/codex-lb/issues/1220)) ([ca10437](https://github.com/Soju06/codex-lb/commit/ca1043779ddcc91f8493d1c62dabc16dcc3be103))
* **proxy:** prevent sequenced websocket replay ([#1223](https://github.com/Soju06/codex-lb/issues/1223)) ([4f891a6](https://github.com/Soju06/codex-lb/commit/4f891a6af0093780e517804c4dd89b3bddb80be8))
* **proxy:** queue bridged requests through response-create gate contention ([#1266](https://github.com/Soju06/codex-lb/issues/1266)) ([87fae43](https://github.com/Soju06/codex-lb/commit/87fae4301583799b1ee72b46f312a2aec95ee8bb))
* **proxy:** reselect only safe websocket turns ([#1207](https://github.com/Soju06/codex-lb/issues/1207)) ([4c3d109](https://github.com/Soju06/codex-lb/commit/4c3d109107e5d6e323b953fae971efdc55890264))
* **proxy:** reserve stream capacity for recovery ([#1188](https://github.com/Soju06/codex-lb/issues/1188)) ([bf0345f](https://github.com/Soju06/codex-lb/commit/bf0345f519a4c5fcf6236fe400500c5f25d441c4))
* **proxy:** route by complete account capability catalogs ([#1205](https://github.com/Soju06/codex-lb/issues/1205)) ([f8815b8](https://github.com/Soju06/codex-lb/commit/f8815b8d30f7ab3816d88f73d88cab7c337556bc))
* **proxy:** send complete Codex identity headers ([#1197](https://github.com/Soju06/codex-lb/issues/1197)) ([d57307b](https://github.com/Soju06/codex-lb/commit/d57307be9ef773224c3e934561f71530614cfaf9))
* **proxy:** set parallel_tool_calls to false for compaction requests ([#1054](https://github.com/Soju06/codex-lb/issues/1054)) ([f212300](https://github.com/Soju06/codex-lb/commit/f212300dbe60492accdb09115a6a64ba87646c86))
* **proxy:** stop local rate-limit selection retry loops ([#1121](https://github.com/Soju06/codex-lb/issues/1121)) ([9de9003](https://github.com/Soju06/codex-lb/commit/9de9003d9f763ec9be45c35e30b0d2881dff4eed))
* **proxy:** stop synthesizing top-level tools for upstream Codex requests ([#1200](https://github.com/Soju06/codex-lb/issues/1200)) ([fc57c9c](https://github.com/Soju06/codex-lb/commit/fc57c9cae992ecc0690a0d7a3dcc17bd0abadd0c)), closes [#1184](https://github.com/Soju06/codex-lb/issues/1184)
* **proxy:** strip internal responses lite header ([#1099](https://github.com/Soju06/codex-lb/issues/1099)) ([6d6be73](https://github.com/Soju06/codex-lb/commit/6d6be73b3abfa1afc1c1667583c3a2d007154ef0))
* **proxy:** strip unsafe HTTP headers before owner-bridge forward ([#1036](https://github.com/Soju06/codex-lb/issues/1036)) ([6d0e62f](https://github.com/Soju06/codex-lb/commit/6d0e62ff6e5f95d5b10d92d32ef57d93ab556f4f))
* **proxy:** support Codex image edit routes ([#1160](https://github.com/Soju06/codex-lb/issues/1160)) ([1bfc5ce](https://github.com/Soju06/codex-lb/commit/1bfc5ce0ea81ce7d34f84da31e1171ebc15f5455))
* **proxy:** synthesize interrupted custom tool call outputs ([#1175](https://github.com/Soju06/codex-lb/issues/1175)) ([264dd03](https://github.com/Soju06/codex-lb/commit/264dd03740ac205b005b1e90ced0a21a11d5f7b3))
* **proxy:** wait on local account cap pressure ([#1155](https://github.com/Soju06/codex-lb/issues/1155)) ([689c6d8](https://github.com/Soju06/codex-lb/commit/689c6d83ae2a166b98cde64ad134e829f179126a))
* **quota-planner:** atomic warmup budget claims ([#1260](https://github.com/Soju06/codex-lb/issues/1260)) ([a8e12f8](https://github.com/Soju06/codex-lb/commit/a8e12f8e34222547a9a0c6e8dc51327a0f7b1f38))
* **quota-planner:** normalize datetimes before database use ([#1043](https://github.com/Soju06/codex-lb/issues/1043)) ([9e3819a](https://github.com/Soju06/codex-lb/commit/9e3819a717b9a0ec0a75a7013abeacfeb62031e3))
* **quota-planner:** normalize decision datetimes for persistence ([#1034](https://github.com/Soju06/codex-lb/issues/1034)) ([9f5ae7c](https://github.com/Soju06/codex-lb/commit/9f5ae7c2d92421081c427bb3bcff07355934f30e))
* **reset-credits:** make redemption replica-safe with durable ledger and claim ([#1257](https://github.com/Soju06/codex-lb/issues/1257)) ([01188e7](https://github.com/Soju06/codex-lb/commit/01188e7c08f009dfb882ce66a0147b7710e33a63))
* **retry:** honor minute/hour and compound retry-after hints ([#1052](https://github.com/Soju06/codex-lb/issues/1052)) ([b19914a](https://github.com/Soju06/codex-lb/commit/b19914a777349d2f5ae3d711aaaf4bb54d793124))
* **scheduling:** harden scheduler leader election for multi-replica safety ([#1253](https://github.com/Soju06/codex-lb/issues/1253)) ([13d3a32](https://github.com/Soju06/codex-lb/commit/13d3a3216e4c5afb64ae3e022c849a0ef5592d9b))
* **ui:** make routing strategy guide clickable cards ([#1229](https://github.com/Soju06/codex-lb/issues/1229)) ([534d953](https://github.com/Soju06/codex-lb/commit/534d9533511ba7c69a6782596b71cd7023e58531))
* **ui:** stabilize account layout and API key dialog ([#1062](https://github.com/Soju06/codex-lb/issues/1062)) ([9e4f766](https://github.com/Soju06/codex-lb/commit/9e4f766f9e6524bd450b7d320e557d9ac57bcf7e))
* **usage:** sync paid-plan upgrades on workspace-less accounts ([#1098](https://github.com/Soju06/codex-lb/issues/1098)) ([65556cb](https://github.com/Soju06/codex-lb/commit/65556cb593425b40e41fefab01167cc6d7b918bf))
* **warmup:** separate idle threshold, fix jitter, redesign warm-up UI ([#1230](https://github.com/Soju06/codex-lb/issues/1230)) ([1c63550](https://github.com/Soju06/codex-lb/commit/1c6355011eac6c6b74687ec11ae0e6c43efe648c))
* **websocket:** avoid fresh retry for tool-output deltas ([#1042](https://github.com/Soju06/codex-lb/issues/1042)) ([a7ec8d2](https://github.com/Soju06/codex-lb/commit/a7ec8d269f39055be5a1dfcf5887667f9d9426ef))
* **zod:** add the zod schema with new enum introduced at [#875](https://github.com/Soju06/codex-lb/issues/875) ([#1102](https://github.com/Soju06/codex-lb/issues/1102)) ([cde6242](https://github.com/Soju06/codex-lb/commit/cde6242e92104af19d90a55de492e25ff85ff5ef))


### Performance Improvements

* **accounts:** serve request-usage summaries from persistent rollup ([#1238](https://github.com/Soju06/codex-lb/issues/1238)) ([f8d4bea](https://github.com/Soju06/codex-lb/commit/f8d4beab1436eacc632462748c21fc57d75f050c))
* **clients:** keep upstream connections and DNS across interactive turns ([#1245](https://github.com/Soju06/codex-lb/issues/1245)) ([08e7a90](https://github.com/Soju06/codex-lb/commit/08e7a9042ed0e380ee4ca59f54a8976da8f2010b))
* **dashboard:** compress responses, cache assets, lazy-load charts ([#1243](https://github.com/Soju06/codex-lb/issues/1243)) ([c01abca](https://github.com/Soju06/codex-lb/commit/c01abcaf0066586cadc8a37e3d846a02c7354a8c))
* **frontend:** code-split dashboard routes ([#1278](https://github.com/Soju06/codex-lb/issues/1278)) ([3e4479d](https://github.com/Soju06/codex-lb/commit/3e4479d94cb3e2b76e33e15b901640ead487c00d))
* **frontend:** self-host JetBrains Mono, drop Google Fonts ([#1279](https://github.com/Soju06/codex-lb/issues/1279)) ([acfb295](https://github.com/Soju06/codex-lb/commit/acfb295e739775b3135dd59f94c0b2376f7df9b4))
* **proxy:** cut pre-upstream DB round trips on interactive turns ([#1241](https://github.com/Soju06/codex-lb/issues/1241)) ([b62797e](https://github.com/Soju06/codex-lb/commit/b62797ec10280e703111a8409be23c183a39fb9d))
* **proxy:** detach stream-end persistence from the response path ([#1269](https://github.com/Soju06/codex-lb/issues/1269)) ([0b43631](https://github.com/Soju06/codex-lb/commit/0b43631630af649f3121ae9c6ed6904447d5c97e))
* **proxy:** make SSE event framing linear instead of quadratic ([#1242](https://github.com/Soju06/codex-lb/issues/1242)) ([ed9d4d5](https://github.com/Soju06/codex-lb/commit/ed9d4d50d06ffd3d46b7f92d4743b6442e4bf9c8))
* **proxy:** parse each SSE event once per layer, skip no-op reserialization ([#1270](https://github.com/Soju06/codex-lb/issues/1270)) ([f3cc5b1](https://github.com/Soju06/codex-lb/commit/f3cc5b12147a2925d71bd5dcad9658ba7c7f818b))
* **request-logs:** cache the listing total per filter signature ([#1277](https://github.com/Soju06/codex-lb/issues/1277)) ([27b982b](https://github.com/Soju06/codex-lb/commit/27b982bce2def6da653ef0dbb8376f34810b8555))
* **request-logs:** skip-scan unfiltered filter-option facets ([#1239](https://github.com/Soju06/codex-lb/issues/1239)) ([7c2cd90](https://github.com/Soju06/codex-lb/commit/7c2cd9073155e524dc1f331898a06f4e42c3d4eb))
* **usage:** aggregate the summary window in SQL, drop dead log refresh ([#1244](https://github.com/Soju06/codex-lb/issues/1244)) ([22544be](https://github.com/Soju06/codex-lb/commit/22544beb3cee2fcf5ddfbd31b5a80cdf38a05a5f))
* **usage:** avoid repeated history cache scans ([#902](https://github.com/Soju06/codex-lb/issues/902)) ([1cf319c](https://github.com/Soju06/codex-lb/commit/1cf319c9196cc3879fa5f5a48317437db6d2408c))


### Documentation

* **codex:** clarify built-in image generation eligibility ([#1181](https://github.com/Soju06/codex-lb/issues/1181)) ([0dafbb4](https://github.com/Soju06/codex-lb/commit/0dafbb42572d51fad3e93173226cc40f5f49c8d2))
* explain routing strategy tradeoffs ([#1119](https://github.com/Soju06/codex-lb/issues/1119)) ([4fb3d41](https://github.com/Soju06/codex-lb/commit/4fb3d410aad56b3fe3b58589e50c53a66e680531))
* **openspec:** archive absent-window-display and label-sync-app-token ([#1303](https://github.com/Soju06/codex-lb/issues/1303)) ([9cb28bb](https://github.com/Soju06/codex-lb/commit/9cb28bb8a78011f047a622445a404dcc9627f607))
* **openspec:** archive adaptive-window and bridge-gate changes ([#1271](https://github.com/Soju06/codex-lb/issues/1271)) ([2f56dca](https://github.com/Soju06/codex-lb/commit/2f56dca2c0b5d281c6e2e8d5a852d273f3bd1e7f))
* **openspec:** archive the live-rate-limit-ingestion change ([#1300](https://github.com/Soju06/codex-lb/issues/1300)) ([36279c5](https://github.com/Soju06/codex-lb/commit/36279c59b490d8e71f597fa421feea441fa6c232))

## [1.20.1](https://github.com/Soju06/codex-lb/compare/v1.20.0...v1.20.1) (2026-06-18)


### Bug Fixes

* **release:** guard stable artifact publishing ([#1049](https://github.com/Soju06/codex-lb/issues/1049)) ([30aa30e](https://github.com/Soju06/codex-lb/commit/30aa30e45f8e3ed5a0542c2973f4d9da6e65c97c))


### Performance Improvements

* **dashboard:** split request log page count ([#1038](https://github.com/Soju06/codex-lb/issues/1038)) ([ea6dc8b](https://github.com/Soju06/codex-lb/commit/ea6dc8bf98236c0bf48f7510a9f9c88adf4bc7e4))

## [1.20.0](https://github.com/Soju06/codex-lb/compare/v1.19.0...v1.20.0) (2026-06-16)


### Features

* **acc-del:** cascade delete request log option  ([#823](https://github.com/Soju06/codex-lb/issues/823)) ([3fac360](https://github.com/Soju06/codex-lb/commit/3fac360b5415f414522cd68dd80a47e7210af5ec))
* **accounts:** add account list sort controls ([#897](https://github.com/Soju06/codex-lb/issues/897)) ([0e413e6](https://github.com/Soju06/codex-lb/commit/0e413e6929261c2ad34c1f060d6d21e70ad4425e))
* **accounts:** add dashboard action for account force-probe ([#895](https://github.com/Soju06/codex-lb/issues/895)) ([72222c5](https://github.com/Soju06/codex-lb/commit/72222c5a815ea0dbc3e67133adae2f5af324f95e))
* **accounts:** export OpenCode auth json ([#757](https://github.com/Soju06/codex-lb/issues/757)) ([530c97f](https://github.com/Soju06/codex-lb/commit/530c97f080093db186cdad92cd30939f64836b77))
* **accounts:** surface email duplicate pairs ([#829](https://github.com/Soju06/codex-lb/issues/829)) ([ab754ff](https://github.com/Soju06/codex-lb/commit/ab754ff0f7e115fe453ea58b108bf69f936afca3)), closes [#787](https://github.com/Soju06/codex-lb/issues/787)
* add reports page with cost/token charts and CSV export ([#854](https://github.com/Soju06/codex-lb/issues/854)) ([f5fcfab](https://github.com/Soju06/codex-lb/commit/f5fcfabe2f849a711e2a70eb12a3ce4acca21de4))
* **api-keys:** add key overview usage stats ([#900](https://github.com/Soju06/codex-lb/issues/900)) ([ed8caab](https://github.com/Soju06/codex-lb/commit/ed8caabec424e6b5b5164b3a2b7df180f55f0547))
* **api:** add app version response header ([#796](https://github.com/Soju06/codex-lb/issues/796)) ([a84d6f4](https://github.com/Soju06/codex-lb/commit/a84d6f4364751ef897ff779b514430615032a856))
* **auth:** proactively refresh stale active accounts ([#928](https://github.com/Soju06/codex-lb/issues/928)) ([163326a](https://github.com/Soju06/codex-lb/commit/163326a3d099e4542e91cca1ca1150c1503f4605))
* **cli:** add Codex session retag command ([#763](https://github.com/Soju06/codex-lb/issues/763)) ([7b67aef](https://github.com/Soju06/codex-lb/commit/7b67aef953d5f01f186720010f8a3eb7456d97b1))
* **config:** flexible location of DATA_DIR by env-variable ([#837](https://github.com/Soju06/codex-lb/issues/837)) ([3787dd3](https://github.com/Soju06/codex-lb/commit/3787dd37e8cdced3ced4cb3e05bd4d0c06d027a4))
* **dashboard-auth:** add read-only guest access ([#703](https://github.com/Soju06/codex-lb/issues/703)) ([1f02ec8](https://github.com/Soju06/codex-lb/commit/1f02ec80314b788352faec2268f4bb93128fa20a))
* **dashboard-ui:** Multiple dashboard changes ([#973](https://github.com/Soju06/codex-lb/issues/973)) ([fc00649](https://github.com/Soju06/codex-lb/commit/fc006492107309a2bbb6a6051539a7e8ecccd488))
* **dashboard:** support weekly pace working days ([#901](https://github.com/Soju06/codex-lb/issues/901)) ([7abbcf8](https://github.com/Soju06/codex-lb/commit/7abbcf8bdf7222bedf19cea4c78566678083db61))
* **frontend:** add upstream proxy controls ([#912](https://github.com/Soju06/codex-lb/issues/912)) ([f1d4826](https://github.com/Soju06/codex-lb/commit/f1d4826579406a960a6355b45f1b8ab05d21e32f))
* **proxy:** add account-bound Codex upstream routing ([#878](https://github.com/Soju06/codex-lb/issues/878)) ([0c01b19](https://github.com/Soju06/codex-lb/commit/0c01b197668613d3e14000a7bbdb1ed93cfd7cc5))
* **proxy:** add SOCKS4/SOCKS5 outbound proxy support via env vars ([#1008](https://github.com/Soju06/codex-lb/issues/1008)) ([c8fcc65](https://github.com/Soju06/codex-lb/commit/c8fcc65a140adf5fdcabd548881b8bd7eb673b64))
* **proxy:** add upstream websocket proxy support ([#758](https://github.com/Soju06/codex-lb/issues/758)) ([4532646](https://github.com/Soju06/codex-lb/commit/4532646e1de3f48339b37bd3024b35f99ab956ce)), closes [#407](https://github.com/Soju06/codex-lb/issues/407)
* **proxy:** restore opportunistic traffic class on main ([#716](https://github.com/Soju06/codex-lb/issues/716)) ([52445aa](https://github.com/Soju06/codex-lb/commit/52445aa70b700e08875c70dadcac18bdb92bdb04))
* **quota:** add reset-confirmed limit warm-up ([#786](https://github.com/Soju06/codex-lb/issues/786)) ([bfc7d6c](https://github.com/Soju06/codex-lb/commit/bfc7d6cd4138047dcc8e691a25019f19286a838f))
* **report:** add window comparison, cleanup openspec and ui fixes ([776dfaa](https://github.com/Soju06/codex-lb/commit/776dfaa30a065ea7a9c4959a5c6b115c236e735d))
* **routing:** add relative availability strategy ([#765](https://github.com/Soju06/codex-lb/issues/765)) ([7227e16](https://github.com/Soju06/codex-lb/commit/7227e169848ffb8580cc0e00f1bc0a9c4260c44f))
* show update indicator for stale runtime version ([#805](https://github.com/Soju06/codex-lb/issues/805)) ([76488a5](https://github.com/Soju06/codex-lb/commit/76488a5e30d120ab54ed063c9a352819437b1733))
* **ui:** log the User-Agent and store it in database ([#882](https://github.com/Soju06/codex-lb/issues/882)) ([1a8e112](https://github.com/Soju06/codex-lb/commit/1a8e11256eae2cbf83587621c453b1f2996ec509))
* **ui:** polish proxy and account dashboard UX ([#937](https://github.com/Soju06/codex-lb/issues/937)) ([522cae5](https://github.com/Soju06/codex-lb/commit/522cae5e4d16e5b1f5abb69de9afb9d21b1500ed))


### Bug Fixes

* **acc:** create `monthly` window for the `free` account due to the policy change ([#909](https://github.com/Soju06/codex-lb/issues/909)) ([50b9add](https://github.com/Soju06/codex-lb/commit/50b9add6dd5425fb74c5fed65cbcda145ca67fcc))
* **accounts:** avoid SQLite window plan for usage trends ([#861](https://github.com/Soju06/codex-lb/issues/861)) ([50b393f](https://github.com/Soju06/codex-lb/commit/50b393f9e987ecef2601382e41ff7c480914497e))
* **accounts:** dedupe request usage rows by request id ([#904](https://github.com/Soju06/codex-lb/issues/904)) ([86e2350](https://github.com/Soju06/codex-lb/commit/86e2350d21fb0b39f3d5f225e46abede49a89e28))
* **accounts:** key imported credentials by workspace ([#865](https://github.com/Soju06/codex-lb/issues/865)) ([47b0c36](https://github.com/Soju06/codex-lb/commit/47b0c3624faf9c40211cbf52957d91ddce4bb5cb))
* **accounts:** mark invalidated credentials for reauth ([#925](https://github.com/Soju06/codex-lb/issues/925)) ([39fb653](https://github.com/Soju06/codex-lb/commit/39fb653c0e779aef30a2ecbfa6608ea4d797a789))
* **accounts:** preserve shared workspace account slots ([#974](https://github.com/Soju06/codex-lb/issues/974)) ([dd4436f](https://github.com/Soju06/codex-lb/commit/dd4436f7dc619894e9a38e6c8f4a0a2510230e7b))
* **api:** tolerate null model filters and truncation ([#886](https://github.com/Soju06/codex-lb/issues/886)) ([cc636d7](https://github.com/Soju06/codex-lb/commit/cc636d7e61bef87bee7f2e8ee988cb8e903fe0c0)), closes [#885](https://github.com/Soju06/codex-lb/issues/885) [#856](https://github.com/Soju06/codex-lb/issues/856)
* **copy:** add clipboard fallback for non-secure contexts ([#843](https://github.com/Soju06/codex-lb/issues/843)) ([58387f0](https://github.com/Soju06/codex-lb/commit/58387f0e5fa0781624f1b355af5df207e9e92297))
* **docker:** pin Postgres upgrade helper digest ([#945](https://github.com/Soju06/codex-lb/issues/945)) ([66a6220](https://github.com/Soju06/codex-lb/commit/66a62204d021fae3d568337daba4c0e685f1a5d0))
* **frontend:** disable browser translation on dashboard ([#908](https://github.com/Soju06/codex-lb/issues/908)) ([a0aea6d](https://github.com/Soju06/codex-lb/commit/a0aea6df9c410185903a021fbef28aa8b40794ea)), closes [#906](https://github.com/Soju06/codex-lb/issues/906)
* **frontend:** guard React DOM against translation mutations ([#929](https://github.com/Soju06/codex-lb/issues/929)) ([ea9f99c](https://github.com/Soju06/codex-lb/commit/ea9f99c6fb253995349fc5a3bee687a179b8b30f))
* **model-registry:** populate bootstrap model metadata ([#750](https://github.com/Soju06/codex-lb/issues/750)) ([5e77320](https://github.com/Soju06/codex-lb/commit/5e77320be78676d6f25a39a7ececaa771d923bb2)), closes [#528](https://github.com/Soju06/codex-lb/issues/528)
* normalize responses instruction messages ([#950](https://github.com/Soju06/codex-lb/issues/950)) ([603c794](https://github.com/Soju06/codex-lb/commit/603c794d74547bd122b8dd43668bcc4637480b89))
* **proxy-responses:** harden concurrent responses routing ([#868](https://github.com/Soju06/codex-lb/issues/868)) ([cb5951d](https://github.com/Soju06/codex-lb/commit/cb5951df0f18f94eac783d57d6f0bac9734c1c7d))
* **proxy:** avoid unsafe websocket previous-response replay ([#802](https://github.com/Soju06/codex-lb/issues/802)) ([b58e724](https://github.com/Soju06/codex-lb/commit/b58e7249a80f04300febbe93362f6230c72fcd16))
* **proxy:** bridge codex compaction triggers ([#977](https://github.com/Soju06/codex-lb/issues/977)) ([bf1ded2](https://github.com/Soju06/codex-lb/commit/bf1ded2e1f994a79cfc05c640ba911ee4e4ffa9c))
* **proxy:** bypass HTTP bridge for input images ([#903](https://github.com/Soju06/codex-lb/issues/903)) ([bcd63c8](https://github.com/Soju06/codex-lb/commit/bcd63c8272b066f0a6ec7d624f07c33b45e26a18))
* **proxy:** classify request budget exhaustion as timeout ([#820](https://github.com/Soju06/codex-lb/issues/820)) ([978797a](https://github.com/Soju06/codex-lb/commit/978797a82a8931f95695d837be2d7cc3cf073703))
* **proxy:** classify stale Codex websocket anchors ([#801](https://github.com/Soju06/codex-lb/issues/801)) ([93ce129](https://github.com/Soju06/codex-lb/commit/93ce1299a73dab1d2f5231bf4d39fb99d2c135ff))
* **proxy:** clear stale HTTP bridge retry errors ([#815](https://github.com/Soju06/codex-lb/issues/815)) ([5aa2162](https://github.com/Soju06/codex-lb/commit/5aa21624ff4528ac9d1cfe17dca37fde9ae2de94))
* **proxy:** extend HTTP Responses stream budget ([#825](https://github.com/Soju06/codex-lb/issues/825)) ([3993c9c](https://github.com/Soju06/codex-lb/commit/3993c9cede74b9ff3450821ae67777885e5b1c13))
* **proxy:** give HTTP bridge long-turn budget ([#819](https://github.com/Soju06/codex-lb/issues/819)) ([ff02923](https://github.com/Soju06/codex-lb/commit/ff029236ae605a481b0d138392a9f88f85de7afc))
* **proxy:** harden responses bridge stale cleanup ([#931](https://github.com/Soju06/codex-lb/issues/931)) ([c90d62b](https://github.com/Soju06/codex-lb/commit/c90d62b72af6bb1bda61650a6b624a4236a4c324))
* **proxy:** improve Cursor chat-completions compatibility ([#833](https://github.com/Soju06/codex-lb/issues/833)) ([a1cb7e0](https://github.com/Soju06/codex-lb/commit/a1cb7e098321287d82046f8f149e16ff0ec05729))
* **proxy:** keep local usage snapshots advisory ([#1030](https://github.com/Soju06/codex-lb/issues/1030)) ([ceb671a](https://github.com/Soju06/codex-lb/commit/ceb671a872de66e2c3513c0cdeb6fea6ccb88d57))
* **proxy:** keep streams alive while account capacity recovers ([#1000](https://github.com/Soju06/codex-lb/issues/1000)) ([8d8061b](https://github.com/Soju06/codex-lb/commit/8d8061bae897863603fd6876d164811a796a5310))
* **proxy:** parse multiline Codex websocket errors ([#810](https://github.com/Soju06/codex-lb/issues/810)) ([1f089f2](https://github.com/Soju06/codex-lb/commit/1f089f2991640847bc8c0c9471f84195aaf5b69f))
* **proxy:** preserve codex image generation tools ([#930](https://github.com/Soju06/codex-lb/issues/930)) ([fb8800f](https://github.com/Soju06/codex-lb/commit/fb8800f463f153bc4861bdb91adcaf7edf24bf6c)), closes [#839](https://github.com/Soju06/codex-lb/issues/839)
* **proxy:** recover websocket terminal auth failures ([#809](https://github.com/Soju06/codex-lb/issues/809)) ([098100f](https://github.com/Soju06/codex-lb/commit/098100f7d84548ab9a2e88b8c4bcc1d9004a6743))
* **proxy:** repair request failure metadata migration ([#870](https://github.com/Soju06/codex-lb/issues/870)) ([0e584fa](https://github.com/Soju06/codex-lb/commit/0e584fa81c0b7e89ac57ba8cc9d5b13b02bd6d54))
* **quota:** keep credit-backed accounts usable ([#764](https://github.com/Soju06/codex-lb/issues/764)) ([6da403a](https://github.com/Soju06/codex-lb/commit/6da403a6195d42943393229cb0c18ba8ba96d277))
* **release:** require validation for canonical beta PRs ([#1032](https://github.com/Soju06/codex-lb/issues/1032)) ([2a64002](https://github.com/Soju06/codex-lb/commit/2a64002b429478273610de00a4ca10f9f5e3d743))
* **repo:** remove Codex sandbox-breaking symlink ([#942](https://github.com/Soju06/codex-lb/issues/942)) ([1b03833](https://github.com/Soju06/codex-lb/commit/1b038334f811af67df54389f2c42345b5391caaa))
* **report-ui:** fix language and onHover Tooltip alignment ([#961](https://github.com/Soju06/codex-lb/issues/961)) ([094d47b](https://github.com/Soju06/codex-lb/commit/094d47be5982dbcde48a48a8723076b5423d6786))
* **report:** add ui changes on report ([776dfaa](https://github.com/Soju06/codex-lb/commit/776dfaa30a065ea7a9c4959a5c6b115c236e735d))
* **report:** multiple fix for report ui ([776dfaa](https://github.com/Soju06/codex-lb/commit/776dfaa30a065ea7a9c4959a5c6b115c236e735d))
* **report:** Multiple fixes and enhances on report ([#990](https://github.com/Soju06/codex-lb/issues/990)) ([776dfaa](https://github.com/Soju06/codex-lb/commit/776dfaa30a065ea7a9c4959a5c6b115c236e735d))
* **security:** harden CodeQL alert surfaces ([#935](https://github.com/Soju06/codex-lb/issues/935)) ([2992b86](https://github.com/Soju06/codex-lb/commit/2992b86d52a1b5fc13cc238ed684b6ef8b816044))
* **sticky-sessions:** chunk delete_entries to avoid sqlite bind overflow ([#828](https://github.com/Soju06/codex-lb/issues/828)) ([20158f9](https://github.com/Soju06/codex-lb/commit/20158f9e5e5e01454f7c9e162f280e01a0b4f27c))


### Performance Improvements

* **dashboard:** load projections in background ([#800](https://github.com/Soju06/codex-lb/issues/800)) ([5c40be8](https://github.com/Soju06/codex-lb/commit/5c40be83dc128754df3c5711d5a5d45f364b9e80))
* **dashboard:** speed up SQLite overview usage reads ([#866](https://github.com/Soju06/codex-lb/issues/866)) ([7b1d208](https://github.com/Soju06/codex-lb/commit/7b1d208ff3f53bf62472c040699e3bd805f6f8da))
* **db:** add raw window usage latest index ([#797](https://github.com/Soju06/codex-lb/issues/797)) ([93be0cd](https://github.com/Soju06/codex-lb/commit/93be0cdc5bbf6f9afedb969d9ff81b7038d41dbf))
* **usage:** avoid SQLite window latest usage lookup ([#862](https://github.com/Soju06/codex-lb/issues/862)) ([65c5f4f](https://github.com/Soju06/codex-lb/commit/65c5f4f56e2f10ca035dbc8a584fedfe77a32f47))


### Documentation

* add plastictaste as a contributor for code, test, and doc ([#1003](https://github.com/Soju06/codex-lb/issues/1003)) ([013b98f](https://github.com/Soju06/codex-lb/commit/013b98fa2d184998f880bc7020eb6ee47fb2911e))
* add PR readiness trapdoors to AGENTS ([#838](https://github.com/Soju06/codex-lb/issues/838)) ([9b0f5c1](https://github.com/Soju06/codex-lb/commit/9b0f5c1e9d5cc17dae6865c199f6527bd38c527a))
* **images:** clarify single-image request contract ([#891](https://github.com/Soju06/codex-lb/issues/891)) ([65b5e72](https://github.com/Soju06/codex-lb/commit/65b5e729be52bb79e0f70fe2cdda8a37d324ac3e))
* **proxy:** explain fast mode service tiers ([#910](https://github.com/Soju06/codex-lb/issues/910)) ([769a12c](https://github.com/Soju06/codex-lb/commit/769a12ca126df42cd7aa086709fbb965e27fa690)), closes [#291](https://github.com/Soju06/codex-lb/issues/291)
* **readme:** clarify plan-dependent model availability ([#893](https://github.com/Soju06/codex-lb/issues/893)) ([5c114a0](https://github.com/Soju06/codex-lb/commit/5c114a08b1fa47c3be1522a43ec7fff9cd861dc9)), closes [#375](https://github.com/Soju06/codex-lb/issues/375) [#219](https://github.com/Soju06/codex-lb/issues/219)
* **readme:** lowercase codex provider name to match Codex 2026-05-23 update ([#798](https://github.com/Soju06/codex-lb/issues/798)) ([a185479](https://github.com/Soju06/codex-lb/commit/a185479f9b080a6c00c503e74ed6947a9e4b5dbe)), closes [#783](https://github.com/Soju06/codex-lb/issues/783)
* **readme:** update all-contributors emoji key link ([#830](https://github.com/Soju06/codex-lb/issues/830)) ([88eeba9](https://github.com/Soju06/codex-lb/commit/88eeba910363ef2b01da6433360479ca282930d6))

## [1.19.0](https://github.com/Soju06/codex-lb/compare/v1.18.2...v1.19.0) (2026-05-25)


### Features

* **accounts:** add export action with audit and no-store safeguards ([#412](https://github.com/Soju06/codex-lb/issues/412)) ([c03e310](https://github.com/Soju06/codex-lb/commit/c03e31023bc0481696f1e85a0d373eaa086ef531))
* **accounts:** add operator-controlled account aliases ([#759](https://github.com/Soju06/codex-lb/issues/759)) ([781e259](https://github.com/Soju06/codex-lb/commit/781e2598b44356c90fc9e5e9c0780a87b59db202))
* **api-ui:** add account cost distribution for API ([#734](https://github.com/Soju06/codex-lb/issues/734)) ([d0a6737](https://github.com/Soju06/codex-lb/commit/d0a6737fb6016a627b23d12810e4a89d7b062ac3))
* **api-ui:** add account pool window usage remaining bar ([#785](https://github.com/Soju06/codex-lb/issues/785)) ([8eee9e2](https://github.com/Soju06/codex-lb/commit/8eee9e2c00e3739d1108f3d98cc4bf075d71900e))
* **api:** add codex /model support for allowed models ([#607](https://github.com/Soju06/codex-lb/issues/607)) ([15874aa](https://github.com/Soju06/codex-lb/commit/15874aa80795486c0bb0a33489a417c8b5613f51))
* **dashboard:** account burn projection card ([#752](https://github.com/Soju06/codex-lb/issues/752)) ([c48a20a](https://github.com/Soju06/codex-lb/commit/c48a20a566aa74213ec909bcc3e798bf835cbeef))
* **dashboard:** present hourly/weekly credits as raw remaining/total ([#612](https://github.com/Soju06/codex-lb/issues/612)) ([b6b2f8b](https://github.com/Soju06/codex-lb/commit/b6b2f8b0b64dbef8b66459e21b9406bdc24a8e94))
* **frontend:** add GitHub link to status bar ([#508](https://github.com/Soju06/codex-lb/issues/508)) ([8577edc](https://github.com/Soju06/codex-lb/commit/8577edc9a2eaeeabc736c2dcc6f3597e2da6e08f))
* **release:** add PR-driven beta release channel ([#732](https://github.com/Soju06/codex-lb/issues/732)) ([72b2962](https://github.com/Soju06/codex-lb/commit/72b2962b1a45f9b4796f4fc11f3f9db69cbceaf0))
* **request-log:** detail cost breakdown for each request ([#694](https://github.com/Soju06/codex-lb/issues/694)) ([cb05d0e](https://github.com/Soju06/codex-lb/commit/cb05d0eca7908b0be6a82ba0ad736382351a6608))
* **ui:** multiple dashboard ui adjustments ([#776](https://github.com/Soju06/codex-lb/issues/776)) ([c933b52](https://github.com/Soju06/codex-lb/commit/c933b527ea285a543fdbc19a94936b8de66eebc4))


### Bug Fixes

* **accounts:** hide zero-capacity primary quota rows ([#770](https://github.com/Soju06/codex-lb/issues/770)) ([8920274](https://github.com/Soju06/codex-lb/commit/8920274add84917a63bf18fbbfb475038ffa778a))
* **accounts:** own DB session in detached token-refresh task ([#774](https://github.com/Soju06/codex-lb/issues/774)) ([3bdc9de](https://github.com/Soju06/codex-lb/commit/3bdc9dea0b524ad0e46a89d1afc727712825eb0b))
* **archive:** stream gzip writes asynchronously ([#725](https://github.com/Soju06/codex-lb/issues/725)) ([67917ca](https://github.com/Soju06/codex-lb/commit/67917ca310775114ac1a6c6f87befa5487d6e857))
* **archive:** throttle backpressure warnings ([#718](https://github.com/Soju06/codex-lb/issues/718)) ([feb0def](https://github.com/Soju06/codex-lb/commit/feb0def4fd69a77ff832bd9ffad97852d8628b45))
* **ci:** harden Codex label sync token writes ([#740](https://github.com/Soju06/codex-lb/issues/740)) ([c40837d](https://github.com/Soju06/codex-lb/commit/c40837dcfeaae8ad22fd73176f8e4f03c0bb1379))
* **ci:** restore main and enforce merge-head gates ([#715](https://github.com/Soju06/codex-lb/issues/715)) ([b061ea5](https://github.com/Soju06/codex-lb/commit/b061ea5d25c503df8d8961d8b0f92d301ee5ef71))
* **ci:** tolerate transient Codex label read failures ([#769](https://github.com/Soju06/codex-lb/issues/769)) ([8fe58fe](https://github.com/Soju06/codex-lb/commit/8fe58fe53f6c8c40196043e9a772e2fe78da9f4c))
* **codex desktop:** restore backend responses compatibility ([#756](https://github.com/Soju06/codex-lb/issues/756)) ([fe591b7](https://github.com/Soju06/codex-lb/commit/fe591b727c9a06aadb5689e1dc9c52550c85b29e))
* Codex websocket pre-created keepalives ([#727](https://github.com/Soju06/codex-lb/issues/727)) ([f52167d](https://github.com/Soju06/codex-lb/commit/f52167dd6b8e7dee3f40b84e118f4c412a8c2ec9))
* **codex_version:** fall back to npm registry when GitHub is rate-limited ([#744](https://github.com/Soju06/codex-lb/issues/744)) ([7d790ba](https://github.com/Soju06/codex-lb/commit/7d790bae893b62ff7216c1c3c0f4f11e17015d4f)), closes [#664](https://github.com/Soju06/codex-lb/issues/664)
* **codex:** accept OpenAI-style backend responses requests ([#755](https://github.com/Soju06/codex-lb/issues/755)) ([838386c](https://github.com/Soju06/codex-lb/commit/838386cc0c66c6c0d5ae42e3bd1d20b8681cc313))
* **limit-warmup:** refresh opt-in state before warm-up ([#778](https://github.com/Soju06/codex-lb/issues/778)) ([a96c487](https://github.com/Soju06/codex-lb/commit/a96c4876359aa811592e76537cc92125e45c5a3a))
* **oauth:** isolate concurrent browser flows ([#753](https://github.com/Soju06/codex-lb/issues/753)) ([409a83e](https://github.com/Soju06/codex-lb/commit/409a83ef5a9c3026a7549c4a63cef4daae1df5cb))
* **openai:** preserve json mode instruction messages ([#731](https://github.com/Soju06/codex-lb/issues/731)) ([b48ed67](https://github.com/Soju06/codex-lb/commit/b48ed67bef119e5dc0929df20188630b3a0cc5b5)), closes [#730](https://github.com/Soju06/codex-lb/issues/730)
* **proxy:** accept /backend-api/codex/v1/&lt;rest&gt; as alias for /backend-api/codex/&lt;rest&gt; ([#610](https://github.com/Soju06/codex-lb/issues/610)) ([0aaaa80](https://github.com/Soju06/codex-lb/commit/0aaaa80d69078634dc9b5fe471da2a2d02e3004f))
* **proxy:** add HTTP bridge keepalive backstop and prewarm timeout ([#736](https://github.com/Soju06/codex-lb/issues/736)) ([28c2430](https://github.com/Soju06/codex-lb/commit/28c243078f7b10d8c08f01f3c6f3bd02f229d056))
* **proxy:** align Codex websocket error parsing ([#789](https://github.com/Soju06/codex-lb/issues/789)) ([714315f](https://github.com/Soju06/codex-lb/commit/714315f4d443dddf1256d7872a123c639316978a))
* **proxy:** allow larger compressed responses bodies ([#772](https://github.com/Soju06/codex-lb/issues/772)) ([67795a1](https://github.com/Soju06/codex-lb/commit/67795a1ae8e5420070502bee5ad029182471bef5))
* **proxy:** bound HTTP bridge startup waits ([#723](https://github.com/Soju06/codex-lb/issues/723)) ([48e7ccf](https://github.com/Soju06/codex-lb/commit/48e7ccf924260255d912d0b9e637b3be37537c8c))
* **proxy:** fail over compact after invalidated token ([#777](https://github.com/Soju06/codex-lb/issues/777)) ([afd23d2](https://github.com/Soju06/codex-lb/commit/afd23d229901d39c99f15bc0bd686b6c7df73ce2))
* **proxy:** fail over reset-prone upstream stalls ([#771](https://github.com/Soju06/codex-lb/issues/771)) ([13dcf74](https://github.com/Soju06/codex-lb/commit/13dcf7434f65ab0ba4a8c1f1136d05b602f4cb01))
* **proxy:** fail over websocket connect timeouts ([#726](https://github.com/Soju06/codex-lb/issues/726)) ([a8b44f7](https://github.com/Soju06/codex-lb/commit/a8b44f77d8ef954e983095ff47fbff21c96e3e8c))
* **proxy:** inline external image URLs in HTTP bridge path ([#794](https://github.com/Soju06/codex-lb/issues/794)) ([5ff6679](https://github.com/Soju06/codex-lb/commit/5ff6679e3b6fc1801080a95cc62986a78d48b7be))
* **proxy:** make Codex Spark quota gating plan-aware ([#751](https://github.com/Soju06/codex-lb/issues/751)) ([a476ecd](https://github.com/Soju06/codex-lb/commit/a476ecd866e9e1f8507be645146aceafec9eb082))
* **proxy:** mask codex chatgpt previous-response websocket errors ([#775](https://github.com/Soju06/codex-lb/issues/775)) ([d39350f](https://github.com/Soju06/codex-lb/commit/d39350f323cfcc024f3c2e125a5d3c813772a933))
* **proxy:** mask websocket prepare continuity errors ([#717](https://github.com/Soju06/codex-lb/issues/717)) ([a0a290b](https://github.com/Soju06/codex-lb/commit/a0a290b0f9c9e2b82dad10a9e6812e84d507cea0))
* **proxy:** recover stale websocket previous response anchors ([#724](https://github.com/Soju06/codex-lb/issues/724)) ([48f083e](https://github.com/Soju06/codex-lb/commit/48f083ef1ffb74be867636abd9fc737e5086692b))
* **proxy:** replay pre-visible websocket drops ([#729](https://github.com/Soju06/codex-lb/issues/729)) ([4471b9a](https://github.com/Soju06/codex-lb/commit/4471b9af4254505b7aa46eeb2097049f215ff6c7))
* **proxy:** report backend context window in v1 models ([#722](https://github.com/Soju06/codex-lb/issues/722)) ([ebabd31](https://github.com/Soju06/codex-lb/commit/ebabd312e23ab62b7a718da332457989d6311e12))
* **proxy:** respect stream_idle_timeout_seconds in HTTP bridge keepalive backstop ([#793](https://github.com/Soju06/codex-lb/issues/793)) ([ccdf99f](https://github.com/Soju06/codex-lb/commit/ccdf99fd4b3695b7f9933af9886b0f9e5d252477))
* **settings:** include all updatable fields in audit changed_fields ([#719](https://github.com/Soju06/codex-lb/issues/719)) ([def95bb](https://github.com/Soju06/codex-lb/commit/def95bb8dc085e83f869a6919a054a4a7502f11a))
* **status:** reconcile background account recovery after resets ([#754](https://github.com/Soju06/codex-lb/issues/754)) ([4b9ada8](https://github.com/Soju06/codex-lb/commit/4b9ada8e398bb4cc50471e2fd3c6186b367b96ed)), closes [#479](https://github.com/Soju06/codex-lb/issues/479)
* **usage:** ignore stale usage after account reset ([#760](https://github.com/Soju06/codex-lb/issues/760)) ([d739ebf](https://github.com/Soju06/codex-lb/commit/d739ebf142b59a06b013f14cb558f004e207939d))


### Performance Improvements

* **dashboard:** memoize per-account depletion EWMA state ([#749](https://github.com/Soju06/codex-lb/issues/749)) ([2abe7a9](https://github.com/Soju06/codex-lb/commit/2abe7a98c7ac95fcc9348b09858dc1f0b7a524b2))


### Documentation

* add Lotfree618 as a contributor for code, test, and 2 more ([#739](https://github.com/Soju06/codex-lb/issues/739)) ([66764f4](https://github.com/Soju06/codex-lb/commit/66764f44aa81e378e0c43fe5e549de766d550d1a))
* add usage reset troubleshooting FAQ ([#710](https://github.com/Soju06/codex-lb/issues/710)) ([b6c35f6](https://github.com/Soju06/codex-lb/commit/b6c35f6cfa6a35f56b93718305ca1755773aac61))
* backfill missing contributors ([#741](https://github.com/Soju06/codex-lb/issues/741)) ([505a208](https://github.com/Soju06/codex-lb/commit/505a2081f5a1a3e7a195888a454d46a822546b80))

## [1.18.2](https://github.com/Soju06/codex-lb/compare/v1.18.1...v1.18.2) (2026-05-19)


### Bug Fixes

* **api-keys:** map enforced service_tier auto/default to outbound omission ([#611](https://github.com/Soju06/codex-lb/issues/611)) ([9a64e23](https://github.com/Soju06/codex-lb/commit/9a64e238f185bfee48069029de9a25b3413ad4d8))
* **api-keys:** size usage reservations from request budget ([#706](https://github.com/Soju06/codex-lb/issues/706)) ([ea72eea](https://github.com/Soju06/codex-lb/commit/ea72eeaac9b8512ba2684f5617c5e6fa04a39fc1))
* **dashboard:** derive quota status from usage windows ([#686](https://github.com/Soju06/codex-lb/issues/686)) ([c463def](https://github.com/Soju06/codex-lb/commit/c463deffecafd745c96a5a9a3fe053e1e6b9f9bf))
* **dashboard:** make weekly credit pace backend-driven ([#692](https://github.com/Soju06/codex-lb/issues/692)) ([313783c](https://github.com/Soju06/codex-lb/commit/313783c17294ded64b4a0fc320384da25308bf3b))
* **db:** recover stale reservations and serialize sqlite writers ([#667](https://github.com/Soju06/codex-lb/issues/667)) ([6635628](https://github.com/Soju06/codex-lb/commit/663562892396d53affc2f2ddb12790d30487e970))
* **model-refresh:** refresh HTTP client on transport errors ([#547](https://github.com/Soju06/codex-lb/issues/547)) ([2087df0](https://github.com/Soju06/codex-lb/commit/2087df09984bf773c4ee1d5dff4ac976162dab52))
* **models:** report full context in v1 metadata ([#681](https://github.com/Soju06/codex-lb/issues/681)) ([c3c977d](https://github.com/Soju06/codex-lb/commit/c3c977d9fdfd5e2fc2a9b7f1903622fd8de46c89))
* **proxy:** cap selector "Try again in" hint at 300s ([#690](https://github.com/Soju06/codex-lb/issues/690)) ([cf09bd6](https://github.com/Soju06/codex-lb/commit/cf09bd6d4ad1bfad91b458681f491ec36fef9772)), closes [#676](https://github.com/Soju06/codex-lb/issues/676) [#678](https://github.com/Soju06/codex-lb/issues/678)
* **proxy:** eliminate /v1 responses cancel/retry stream contamination ([#696](https://github.com/Soju06/codex-lb/issues/696)) ([c9da497](https://github.com/Soju06/codex-lb/commit/c9da4974c9b10217e83f7dc0a81f5207337c7c58))
* **proxy:** harden long Codex websocket turns ([#674](https://github.com/Soju06/codex-lb/issues/674)) ([12bec0f](https://github.com/Soju06/codex-lb/commit/12bec0f37f853342d3fa6eab1624bccd1c20d961))
* **proxy:** include sticky thread in budget-pressure guard ([#514](https://github.com/Soju06/codex-lb/issues/514)) ([1e2c6d6](https://github.com/Soju06/codex-lb/commit/1e2c6d6fb49bb74bae2707f7afb5de6514c95a73))
* **proxy:** keep idle timeout classification after scheduler jitter ([#693](https://github.com/Soju06/codex-lb/issues/693)) ([17e8abc](https://github.com/Soju06/codex-lb/commit/17e8abc0eca7cb823eb3c7f7e9687b45dca920a8))
* **proxy:** mask partial previous-response stream errors ([#689](https://github.com/Soju06/codex-lb/issues/689)) ([a4a138c](https://github.com/Soju06/codex-lb/commit/a4a138cd3003ad891212760f4ffe63bab798e9f7))
* **proxy:** persist request logs outside cancellation ([#688](https://github.com/Soju06/codex-lb/issues/688)) ([6e8fa56](https://github.com/Soju06/codex-lb/commit/6e8fa56fe07967d74b7e84b7757238425a989e5f))
* **proxy:** repair interrupted Codex response continuity ([#698](https://github.com/Soju06/codex-lb/issues/698)) ([682447f](https://github.com/Soju06/codex-lb/commit/682447f2981f608bd94e19dce3c58a464c564568))
* **proxy:** trim durable full-resend continuations ([#687](https://github.com/Soju06/codex-lb/issues/687)) ([dfc38c0](https://github.com/Soju06/codex-lb/commit/dfc38c0d35398012086e2bac7c92c27a13ce8441))
* **security:** remediate Docker code scanning alerts ([#699](https://github.com/Soju06/codex-lb/issues/699)) ([de24c2e](https://github.com/Soju06/codex-lb/commit/de24c2ea374b3b398792dd2e61f2cb7efcab233d))


### Documentation

* add AnobleSCM as a contributor for code, and test ([#695](https://github.com/Soju06/codex-lb/issues/695)) ([718931e](https://github.com/Soju06/codex-lb/commit/718931e7d036cd2ab57cec9a9d6507bb5231c3d8))
* add jgorostegui as contributor ([#697](https://github.com/Soju06/codex-lb/issues/697)) ([d9d5a6e](https://github.com/Soju06/codex-lb/commit/d9d5a6e8d8bf1067ec8db4e98aeb2855e5a75de5))
* add linusmixson as contributor ([#705](https://github.com/Soju06/codex-lb/issues/705)) ([f3ad60a](https://github.com/Soju06/codex-lb/commit/f3ad60aa4933ffde83096bc7c4da7b224cb4ce84))

## [1.18.1](https://github.com/Soju06/codex-lb/compare/v1.18.0...v1.18.1) (2026-05-17)


### Bug Fixes

* **db,firewall:** validate pooled connections + raise IP cache TTL ([#679](https://github.com/Soju06/codex-lb/issues/679)) ([f46a5de](https://github.com/Soju06/codex-lb/commit/f46a5de6afed70553381d76532b477ad9fdb2ecd))
* **db,firewall:** validate pooled connections + raise IP cache TTL ([#679](https://github.com/Soju06/codex-lb/issues/679)) ([f46a5de](https://github.com/Soju06/codex-lb/commit/f46a5de6afed70553381d76532b477ad9fdb2ecd)), closes [#672](https://github.com/Soju06/codex-lb/issues/672)
* **proxy:** proxy Codex control-plane protocol ([#596](https://github.com/Soju06/codex-lb/issues/596)) ([1ca7d2e](https://github.com/Soju06/codex-lb/commit/1ca7d2e8a20375f0062866de6296792954ff37a4))
* **proxy:** replay HTTP bridge quota failures ([#634](https://github.com/Soju06/codex-lb/issues/634)) ([ad34477](https://github.com/Soju06/codex-lb/commit/ad3447776e8312f8bd1967dfaa659b8961916882))
* **proxy:** suppress duplicate side-effect tool calls ([#586](https://github.com/Soju06/codex-lb/issues/586)) ([bc5d1bd](https://github.com/Soju06/codex-lb/commit/bc5d1bd0a97cbcc2a292ec4f615185409322327d))


### Documentation

* add balakumardev as a contributor for ideas ([#468](https://github.com/Soju06/codex-lb/issues/468)) ([1c75087](https://github.com/Soju06/codex-lb/commit/1c750879c16f2714a25055af93ba6fec60f15d6c))

## [1.18.0](https://github.com/Soju06/codex-lb/compare/v1.17.0...v1.18.0) (2026-05-17)


### Features

* **accounts:** expose weekly token pace data ([#655](https://github.com/Soju06/codex-lb/issues/655)) ([9bd5bc3](https://github.com/Soju06/codex-lb/commit/9bd5bc3b73803935fff437437b0a038002177265))
* **acc:** preserve metrics when the account is deleted ([#640](https://github.com/Soju06/codex-lb/issues/640)) ([4aee3aa](https://github.com/Soju06/codex-lb/commit/4aee3aaa26f32bd2c6ac7206afefc70637bc4ea3))
* **dashboard:** show weekly token pace card ([#656](https://github.com/Soju06/codex-lb/issues/656)) ([998e2f0](https://github.com/Soju06/codex-lb/commit/998e2f058c2218a69377ce054199d76d4e181107))
* **observability:** add conversation archive backend ([#653](https://github.com/Soju06/codex-lb/issues/653)) ([1473269](https://github.com/Soju06/codex-lb/commit/147326907c840f7641bbd353807388743dd6a74b))
* **observability:** add conversation archive viewer ([#654](https://github.com/Soju06/codex-lb/issues/654)) ([06ceac7](https://github.com/Soju06/codex-lb/commit/06ceac750b2e68d5b9d7cb0080f87a7cffcaf5cc))


### Bug Fixes

* **api:** add back the account selection on api creation ([#594](https://github.com/Soju06/codex-lb/issues/594)) ([f9b62bf](https://github.com/Soju06/codex-lb/commit/f9b62bfdee061a2b1011e804041f631cee1804ec))
* **auth:** deactivate account on refresh-time token_expired ([#600](https://github.com/Soju06/codex-lb/issues/600)) ([7b0e0ff](https://github.com/Soju06/codex-lb/commit/7b0e0ff9a6b28020e87dbe23c17c1cc8fb498298))
* **chat-completions:** drop unknown message-object keys during coercion ([#637](https://github.com/Soju06/codex-lb/issues/637)) ([d314d00](https://github.com/Soju06/codex-lb/commit/d314d00ccfd60245e8792b8282766e94742a3cb8))
* **dashboard-auth:** reject passwords longer than bcrypt's 72-byte limit ([#598](https://github.com/Soju06/codex-lb/issues/598)) ([d9b0493](https://github.com/Soju06/codex-lb/commit/d9b0493879a4e2059f70838c4334eda47c900dd2))
* **frontend/auth:** cap dashboard password at 72 UTF-8 bytes ([#615](https://github.com/Soju06/codex-lb/issues/615)) ([#647](https://github.com/Soju06/codex-lb/issues/647)) ([7ba02b9](https://github.com/Soju06/codex-lb/commit/7ba02b97740ab642708b46732bc542ef5d01f2c2))
* **oauth:** start device polling on oauth start ([#635](https://github.com/Soju06/codex-lb/issues/635)) ([94fa0bc](https://github.com/Soju06/codex-lb/commit/94fa0bc3f615679157a82e151b372370842dc23a))
* **proxy:** classify upstream overloaded_error as retryable transient ([#601](https://github.com/Soju06/codex-lb/issues/601)) ([8ef0833](https://github.com/Soju06/codex-lb/commit/8ef0833c58a8a8964f5b1d42914bc83494320d52))
* **proxy:** make /v1/responses streams parseable by the OpenAI SDK ([#639](https://github.com/Soju06/codex-lb/issues/639)) ([febf4b6](https://github.com/Soju06/codex-lb/commit/febf4b63156598084cafd209ed88534cffd90ad6))
* **proxy:** mask single previous response misses ([#516](https://github.com/Soju06/codex-lb/issues/516)) ([67cc11f](https://github.com/Soju06/codex-lb/commit/67cc11f831a1e39fc1a91a709b2168e37016e9b5))
* **proxy:** pre-validate strict function tool schemas ([#658](https://github.com/Soju06/codex-lb/issues/658)) ([0998cac](https://github.com/Soju06/codex-lb/commit/0998cacd25f9e057a790155c07b2d121a697d46e))
* **proxy:** support Pro Lite account routing ([#558](https://github.com/Soju06/codex-lb/issues/558)) ([a737c7e](https://github.com/Soju06/codex-lb/commit/a737c7e66e9464ef81d64d445b440019f8e90762))
* **proxy:** trim anchored http bridge replay inputs ([#652](https://github.com/Soju06/codex-lb/issues/652)) ([3d682a6](https://github.com/Soju06/codex-lb/commit/3d682a6dd0d2a2b99a8ed9a164e81403fcb8bce4))
* **proxy:** trim replayed websocket tool inputs ([#651](https://github.com/Soju06/codex-lb/issues/651)) ([0ea6293](https://github.com/Soju06/codex-lb/commit/0ea6293ea60282880cd39e46e291f0eafdeb16c0))
* **proxy:** trim websocket codex full-replay continuations ([#650](https://github.com/Soju06/codex-lb/issues/650)) ([e503b06](https://github.com/Soju06/codex-lb/commit/e503b068bea04eec70a5db9d5d0c3ddd40fab7f9))
* remove unsupported `type` field from issue forms ([#638](https://github.com/Soju06/codex-lb/issues/638)) ([a1ef739](https://github.com/Soju06/codex-lb/commit/a1ef73925391523752e9260b7f230eabe0743b64))


### Performance Improvements

* add index to db ([#613](https://github.com/Soju06/codex-lb/issues/613)) ([852be82](https://github.com/Soju06/codex-lb/commit/852be82861794893c9429d5add1a1b1250155f1c))


### Documentation

* add aruis as a contributor for code, test, and bug ([#646](https://github.com/Soju06/codex-lb/issues/646)) ([ba1948b](https://github.com/Soju06/codex-lb/commit/ba1948be1085290897785d63acca66d2e1560e00))
* add issue forms, PR template, and community health files ([#614](https://github.com/Soju06/codex-lb/issues/614)) ([d1d6360](https://github.com/Soju06/codex-lb/commit/d1d6360d2c88159f87bbc4ac2ec7b43e10fa29e8))
* add JeffKandt as a contributor for test, and review ([#606](https://github.com/Soju06/codex-lb/issues/606)) ([28332ad](https://github.com/Soju06/codex-lb/commit/28332adf9114233af286c38caacc7089458dfc4c))
* add jumski, mgwals, ozpool, klaascommerce as contributors ([#641](https://github.com/Soju06/codex-lb/issues/641)) ([ff2f237](https://github.com/Soju06/codex-lb/commit/ff2f237e759d358a69327e8508e80883a5cddcaa))
* add Komzpa as a contributor for code, and bug ([#603](https://github.com/Soju06/codex-lb/issues/603)) ([8a0cfdb](https://github.com/Soju06/codex-lb/commit/8a0cfdb326a699415e88280ba0582f3fb40ed324))
* **contributing:** codify merge gates, collaborator rules, and bus-factor clause ([#642](https://github.com/Soju06/codex-lb/issues/642)) ([91b39fd](https://github.com/Soju06/codex-lb/commit/91b39fdb897bd9a88a45a983b6e28e636e8524af))

## [1.17.0](https://github.com/Soju06/codex-lb/compare/v1.16.0...v1.17.0) (2026-05-12)


### Features

* **dash:** sort the pie in decending order for better graphing. ([#580](https://github.com/Soju06/codex-lb/issues/580)) ([3a60855](https://github.com/Soju06/codex-lb/commit/3a60855f31d86c28e5a0ab7990cead61da4f0e52))


### Bug Fixes

* **accounts:** recover quota status from usage refresh ([#559](https://github.com/Soju06/codex-lb/issues/559)) ([ee747d3](https://github.com/Soju06/codex-lb/commit/ee747d373b50386461ed41ec6dc463cb14912a57))
* **chat:** resolve parallel tool_call argument duplication via output_index routing ([#543](https://github.com/Soju06/codex-lb/issues/543)) ([6b1cb47](https://github.com/Soju06/codex-lb/commit/6b1cb47e3e39a9825b25282b0f8ec2911743786a))
* **proxy:** emit text deltas for final response output ([#504](https://github.com/Soju06/codex-lb/issues/504)) ([b9c2474](https://github.com/Soju06/codex-lb/commit/b9c24748eb983a002c007fe5fbd8dbfc48135efa))
* **proxy:** expose drain status for graceful deploys ([#564](https://github.com/Soju06/codex-lb/issues/564)) ([a2fca41](https://github.com/Soju06/codex-lb/commit/a2fca41791bd62862a439b7562b7b69deefa615d))
* **proxy:** handle model fetch timeouts ([#541](https://github.com/Soju06/codex-lb/issues/541)) ([d4520d7](https://github.com/Soju06/codex-lb/commit/d4520d7ad7d15d3676b1ba46a91be149f7fe2854))
* **proxy:** inject SSE keepalive comment frames to prevent client stream hangs [Codex getting stuck issue] ([#524](https://github.com/Soju06/codex-lb/issues/524)) ([66302c3](https://github.com/Soju06/codex-lb/commit/66302c3efe026813fb4bd48c5754fc3b7926dfbd))
* **proxy:** narrow budget-safe gate to primary usage ([#561](https://github.com/Soju06/codex-lb/issues/561)) ([3ed7834](https://github.com/Soju06/codex-lb/commit/3ed78347e462c99f9b6950534b395e4850ae6e1b))
* **proxy:** preserve websocket stream error statuses ([#585](https://github.com/Soju06/codex-lb/issues/585)) ([8530f89](https://github.com/Soju06/codex-lb/commit/8530f89374e9c648f5fb91deaa9adaf244c3535c))
* there is no primary quota for free account, which cause the pie chart wrong on 5h ([#579](https://github.com/Soju06/codex-lb/issues/579)) ([97b1de4](https://github.com/Soju06/codex-lb/commit/97b1de44e437bc9ed7a5405ffc42474d18ac71bb))
* **upstream:** drop top_p because majority of gpt-5 don't support it, same as temperature ([#538](https://github.com/Soju06/codex-lb/issues/538)) ([c7cc61e](https://github.com/Soju06/codex-lb/commit/c7cc61e4a88467517912c901e483f09d0130e1bb))


### Documentation

* add e1ektr0 as a contributor for code, and test ([#581](https://github.com/Soju06/codex-lb/issues/581)) ([26372cc](https://github.com/Soju06/codex-lb/commit/26372cc273a45c07b84234799ae0da147e71c683))

## [1.16.0](https://github.com/Soju06/codex-lb/compare/v1.15.0...v1.16.0) (2026-05-10)


### Features

* **accounts:** split compact quota row display ([#562](https://github.com/Soju06/codex-lb/issues/562)) ([9581fe7](https://github.com/Soju06/codex-lb/commit/9581fe7c65f025780943486757a0c8020d7b7917))
* add API key filter for dashboard request logs ([#497](https://github.com/Soju06/codex-lb/issues/497)) ([43cbdac](https://github.com/Soju06/codex-lb/commit/43cbdac318c3b84944f010c1bc8421b81a4cf605))
* **auth:** make dashboard session lifetime configurable ([#465](https://github.com/Soju06/codex-lb/issues/465)) ([386e0e9](https://github.com/Soju06/codex-lb/commit/386e0e93ca0bfb5d086e2a260c8e491c226f4f0a))
* **proxy:** add /backend-api/files upload protocol ([#515](https://github.com/Soju06/codex-lb/issues/515)) ([7ecb77a](https://github.com/Soju06/codex-lb/commit/7ecb77ae854591e1e6c4e50e785573c74b7ca68e))
* **proxy:** add OpenAI-compatible /v1/images API (gpt-image-2 via image_generation tool) ([#498](https://github.com/Soju06/codex-lb/issues/498)) ([359743d](https://github.com/Soju06/codex-lb/commit/359743d086e45b0b4ca14502d8d3fbfea628b939))
* **proxy:** make upstream response.create max bytes configurable via env var ([#476](https://github.com/Soju06/codex-lb/issues/476)) ([753c040](https://github.com/Soju06/codex-lb/commit/753c040dbd77634f6b281cbe4e1f1f6992fee1cf))


### Bug Fixes

* **api-limit:** Add fallback for api limit reset ([#475](https://github.com/Soju06/codex-lb/issues/475)) ([61386dc](https://github.com/Soju06/codex-lb/commit/61386dcc5d24147a46f30201fdb7d2879c9e8b9d))
* **auth:** preserve existing session expiry through TOTP and tighten hour input ([#511](https://github.com/Soju06/codex-lb/issues/511)) ([4b10807](https://github.com/Soju06/codex-lb/commit/4b1080730aa4bfd3ef9fd35b843ac0743bb6f8ae))
* **chat-completions:** normalize provider thinking aliases ([#424](https://github.com/Soju06/codex-lb/issues/424)) ([4419771](https://github.com/Soju06/codex-lb/commit/4419771c0c7791b20a899c07a65c74879c56f978))
* **db:** size background pool for burst traffic ([#563](https://github.com/Soju06/codex-lb/issues/563)) ([1e397e8](https://github.com/Soju06/codex-lb/commit/1e397e806de92a8eb7f8fbb9326ffdebdd75e6ea))
* **oauth:** make manual callback idempotent ([#481](https://github.com/Soju06/codex-lb/issues/481)) ([c72b68a](https://github.com/Soju06/codex-lb/commit/c72b68a74c9010a34e9503557f7fe027d6cfb922))
* **openspec:** satisfy strict purpose validation ([#552](https://github.com/Soju06/codex-lb/issues/552)) ([1d88236](https://github.com/Soju06/codex-lb/commit/1d882362bf9813488f1b2d9f40f32d67d491b453))
* **proxy:** reject `input_image.file_id` / `sediment://` with 400 `unsupported_input_image_format`, plus HTTP responses bridge hardening (close-code 1000 fail-fast classifier, payload-size HTTP transport auto-fallback, per-request bridge bypass for oversized payloads). The original inline-rewrite from #571 was narrowed in [#574](https://github.com/Soju06/codex-lb/pull/574) after upstream verification showed `input_image.file_id` is not an accepted shape on the Responses API. ([#571](https://github.com/Soju06/codex-lb/pull/571), [#574](https://github.com/Soju06/codex-lb/pull/574))
* **proxy:** load balancer filter ([#485](https://github.com/Soju06/codex-lb/issues/485)) ([b7b150d](https://github.com/Soju06/codex-lb/commit/b7b150d7bc91a375e65483dc896652d19d4595df))
* **proxy:** map unsupported reasoning effort 'minimal' to a supported value ([#494](https://github.com/Soju06/codex-lb/issues/494)) ([5278f84](https://github.com/Soju06/codex-lb/commit/5278f847c2dce72d7118761e152dc17f213b9854))
* **proxy:** pre-validate strict JSON schemas to surface invalid_json_schema ([#491](https://github.com/Soju06/codex-lb/issues/491)) ([#495](https://github.com/Soju06/codex-lb/issues/495)) ([ecc1bca](https://github.com/Soju06/codex-lb/commit/ecc1bcae17ad916684419a15ee440d475d21947d))
* **proxy:** retry transient stream timeouts ([#551](https://github.com/Soju06/codex-lb/issues/551)) ([77944c9](https://github.com/Soju06/codex-lb/commit/77944c93b61c516f205681e1b09bbba38c46f88e))
* **proxy:** return api-key limits from v1 usage ([#501](https://github.com/Soju06/codex-lb/issues/501)) ([694ec18](https://github.com/Soju06/codex-lb/commit/694ec180881cbd89c949e68d93e77fc4c9465a2d))
* **proxy:** use `DEFAULT_HOME_DIR` for oversized `response.create` dumps so non-container deploys (notably macOS `uv tool` / LaunchAgent installs) can write the debug dump path. Resolves [#556](https://github.com/Soju06/codex-lb/issues/556). ([#575](https://github.com/Soju06/codex-lb/pull/575))
* **proxy:** revert `slim oversized response.create history` from #560. The history-slimming approach conflicted with prompt-cache affinity, mis-trained the assistant on its own prior speech via the omission notice, and could break the WebSocket `previous_response_id` continuity. The portable dump-path slice from #560 was re-landed in #575; the broader design discussion is tracked in [#568](https://github.com/Soju06/codex-lb/issues/568). ([#569](https://github.com/Soju06/codex-lb/pull/569))
* **types:** clear existing ty diagnostics ([#517](https://github.com/Soju06/codex-lb/issues/517)) ([0cd5d4e](https://github.com/Soju06/codex-lb/commit/0cd5d4ebe49e4507e4aaa937c940f198e77ce7b0))


### Documentation

* add Komzpa as a contributor for code ([#531](https://github.com/Soju06/codex-lb/issues/531)) ([5bf5d94](https://github.com/Soju06/codex-lb/commit/5bf5d944fc200833cec0f3b82391c3a3333396cb))
* add mikabytes as a contributor for code, doc, and test ([#509](https://github.com/Soju06/codex-lb/issues/509)) ([22cc5f8](https://github.com/Soju06/codex-lb/commit/22cc5f8ef1e416ef6b374f484469edf4e5f24c0b))
* add rio-jeong as a contributor for code, bug, and test ([#492](https://github.com/Soju06/codex-lb/issues/492)) ([f1e2d90](https://github.com/Soju06/codex-lb/commit/f1e2d906f270a402a2c881885c51ae84fdc06fee))
* add stemirkhan as a contributor for bug ([#505](https://github.com/Soju06/codex-lb/issues/505)) ([7170b13](https://github.com/Soju06/codex-lb/commit/7170b1368070e0e9b5954d8a4da2c513f72f3442))
* add stemirkhan as a contributor for code, doc, and test ([#503](https://github.com/Soju06/codex-lb/issues/503)) ([dbda5c7](https://github.com/Soju06/codex-lb/commit/dbda5c74a188399190272b1a9a4c108a57678930))
* add tobwen as a contributor for code, test, and bug ([#489](https://github.com/Soju06/codex-lb/issues/489)) ([1ac1fe2](https://github.com/Soju06/codex-lb/commit/1ac1fe2f5771d6549e1e6c15a7add2ef38ac5912))

## [1.15.0](https://github.com/Soju06/codex-lb/compare/v1.14.1...v1.15.0) (2026-04-24)


### Features

* **proxy:** add GPT-5.5 and GPT-5.5 Pro model support ([#477](https://github.com/Soju06/codex-lb/issues/477)) ([9c2cd97](https://github.com/Soju06/codex-lb/commit/9c2cd972687ec717b53308b154ad1c0044391a87))


### Bug Fixes

* **proxy:** inject session-level previous_response_id to enable input trimming for all clients ([#456](https://github.com/Soju06/codex-lb/issues/456)) ([637fa85](https://github.com/Soju06/codex-lb/commit/637fa85e6aadc4ef363e379d5a3acb2a5bbbf900))
* **proxy:** prevent admission semaphore leak and raise concurrency limits ([#466](https://github.com/Soju06/codex-lb/issues/466)) ([015f669](https://github.com/Soju06/codex-lb/commit/015f669e44826ac4373f9410ba78d596b97995ae))

## [1.14.1](https://github.com/Soju06/codex-lb/compare/v1.14.0...v1.14.1) (2026-04-22)


### Bug Fixes

* **bootstrap:** log first-run token at WARNING, not INFO ([#459](https://github.com/Soju06/codex-lb/issues/459)) ([179cb4a](https://github.com/Soju06/codex-lb/commit/179cb4a825831d91cbd5d5b22b3805c212b44536))
* **proxy:** harden continuity recovery, safe WS replay, and shutdown/restart bridge lifecycle ([#415](https://github.com/Soju06/codex-lb/issues/415)) ([4fccca1](https://github.com/Soju06/codex-lb/commit/4fccca1e994397a13c885d1a98a24988527df43e))


### Documentation

* add stemirkhan as a contributor for code, and test ([#452](https://github.com/Soju06/codex-lb/issues/452)) ([86bf3cd](https://github.com/Soju06/codex-lb/commit/86bf3cd8f9c1814de9268084a9306cd99f8a5937))

## [1.14.0](https://github.com/Soju06/codex-lb/compare/v1.13.1...v1.14.0) (2026-04-21)


### Features

* **api-keys:** show assigned account availability in picker ([#422](https://github.com/Soju06/codex-lb/issues/422)) ([81804ab](https://github.com/Soju06/codex-lb/commit/81804ab8b6e372da78018e220984dfcb5c0a7bbf))
* **dashboard:** show account plan in request logs table ([#425](https://github.com/Soju06/codex-lb/issues/425)) ([dbf4775](https://github.com/Soju06/codex-lb/commit/dbf4775ec7042ee72c1f8932b1a52079aab1c854))


### Bug Fixes

* **api-keys:** reuse shared copy button for created keys ([#432](https://github.com/Soju06/codex-lb/issues/432)) ([b59f1c8](https://github.com/Soju06/codex-lb/commit/b59f1c8f1585746440860f319eae0621166de371))
* **proxy:** prefer budget-safe routing and support image-generation compatibility ("code":"invalid_request_error","param":"tools") ([#421](https://github.com/Soju06/codex-lb/issues/421)) ([e632d94](https://github.com/Soju06/codex-lb/commit/e632d9476ed12df2d9c0d5986eab80b420835ff8))
* **proxy:** prevent context blowup by trimming input on client-supplied previous_response_id ([#448](https://github.com/Soju06/codex-lb/issues/448)) ([d80fc0c](https://github.com/Soju06/codex-lb/commit/d80fc0c68cdce70a299588daa8ad04cd82f9bfa0))

## [1.13.1](https://github.com/Soju06/codex-lb/compare/v1.13.0...v1.13.1) (2026-04-16)


### Bug Fixes

* **auth:** accept API keys on /api/codex/usage ([#417](https://github.com/Soju06/codex-lb/issues/417)) ([d75981d](https://github.com/Soju06/codex-lb/commit/d75981dde5a33098e674431847e29205322aa31d))
* replace reject-fast admission with wait-then-reject and tune HA defaults ([#413](https://github.com/Soju06/codex-lb/issues/413)) ([8d6d7c0](https://github.com/Soju06/codex-lb/commit/8d6d7c0c358fdc4b2a7cc83d94c3f2f7f413fbdf))

## [1.13.0](https://github.com/Soju06/codex-lb/compare/v1.12.0...v1.13.0) (2026-04-14)


### Features

* **auth:** add dashboard proxy auth modes ([#366](https://github.com/Soju06/codex-lb/issues/366)) ([ed4a754](https://github.com/Soju06/codex-lb/commit/ed4a7546b57b6987b62d7188f4af013d6f4d598b))
* auto-generate bootstrap token and enable sticky/reset defaults ([#377](https://github.com/Soju06/codex-lb/issues/377)) ([79e5f13](https://github.com/Soju06/codex-lb/commit/79e5f13dd22b5a47f85e3508a44a4b1ce7dd72b9))
* **ui:** UI adjustments on dashboards ([#379](https://github.com/Soju06/codex-lb/issues/379)) ([0f80ca2](https://github.com/Soju06/codex-lb/commit/0f80ca2db4857fe97f79f5c9cf2e6abe9d88b61d))


### Bug Fixes

* **auth:** allow explicit unauthenticated proxy client CIDRs ([#399](https://github.com/Soju06/codex-lb/issues/399)) ([1c27c7a](https://github.com/Soju06/codex-lb/commit/1c27c7af4738fb8454b93df2eb77cf6d82a6a4b8))
* **auth:** harden dashboard auth modes (Codex review follow-up) ([#384](https://github.com/Soju06/codex-lb/issues/384)) ([d106a71](https://github.com/Soju06/codex-lb/commit/d106a7137364060ea869dc0cd47862333db7f4b7))
* **http-bridge:** propagate bridged Spark model errors as HTTP 400 ([#388](https://github.com/Soju06/codex-lb/issues/388)) ([7b2998c](https://github.com/Soju06/codex-lb/commit/7b2998cd99b4837a09047c5218364da98ca6655a))
* **proxy:** harden admission control and usage refresh ([#372](https://github.com/Soju06/codex-lb/issues/372)) ([8698c0f](https://github.com/Soju06/codex-lb/commit/8698c0fd11deedb2d10e6d506c8b9ee80931b2b7))
* **proxy:** hide bridge topology behind owner handoff ([#363](https://github.com/Soju06/codex-lb/issues/363)) ([d10ea17](https://github.com/Soju06/codex-lb/commit/d10ea172b47f51480a5d4fd255a7f1ec2cbdccda))
* **proxy:** preserve previous_response_id on bridge recovery to prevent context blowup ([#397](https://github.com/Soju06/codex-lb/issues/397)) ([85802e6](https://github.com/Soju06/codex-lb/commit/85802e64bdde414b576aac2c299d3a075f8d603b))
* **proxy:** websocket connect-phase failover + deterministic failover integration tests ([#396](https://github.com/Soju06/codex-lb/issues/396)) ([20ddb3b](https://github.com/Soju06/codex-lb/commit/20ddb3b490e91648b354c7d773dccaf348ed92b7))
* **ui:** some append fix for [#379](https://github.com/Soju06/codex-lb/issues/379) ([#386](https://github.com/Soju06/codex-lb/issues/386)) ([9cf7be7](https://github.com/Soju06/codex-lb/commit/9cf7be7f1d5aefcb821914ccee54f10248b8d343))


### Documentation

* add aruis as a contributor for doc ([#382](https://github.com/Soju06/codex-lb/issues/382)) ([1b5c216](https://github.com/Soju06/codex-lb/commit/1b5c216f9d4a9e35f9ee8f5d43fa567968640eb4))
* add balakumardev and ihazgithub as contributors for code and test ([a9e7e89](https://github.com/Soju06/codex-lb/commit/a9e7e894121102c80d911d0a27f066be3564a626))
* add huzky-v as a contributor for code, and test ([#393](https://github.com/Soju06/codex-lb/issues/393)) ([f6b0134](https://github.com/Soju06/codex-lb/commit/f6b01341816ce853fb35ee0eb80f290e0359711d))
* add Kazet111 as a contributor for code, and test ([#403](https://github.com/Soju06/codex-lb/issues/403)) ([6df46c5](https://github.com/Soju06/codex-lb/commit/6df46c54e1932657363948a57bca706fae9a37ad))
* add OverHash as a contributor for code, and test ([#394](https://github.com/Soju06/codex-lb/issues/394)) ([38ffedb](https://github.com/Soju06/codex-lb/commit/38ffedb9ca75355c9ca99603e94a4435265dffaa))
* add SHAREN as a contributor for code, and test ([#381](https://github.com/Soju06/codex-lb/issues/381)) ([cf65c04](https://github.com/Soju06/codex-lb/commit/cf65c04ceb5e493f1d8a407ea72753510eb1a4b3))
* **api-keys:** clarify local-only behavior when auth is disabled ([#374](https://github.com/Soju06/codex-lb/issues/374)) ([54e9aa9](https://github.com/Soju06/codex-lb/commit/54e9aa90fa888c48f487092ec5e2e1a6cc1fdce2))

## [1.12.0](https://github.com/Soju06/codex-lb/compare/v1.11.0...v1.12.0) (2026-04-08)


### Features

* add accounts as pools for api to use ([#338](https://github.com/Soju06/codex-lb/issues/338)) ([659f7dc](https://github.com/Soju06/codex-lb/commit/659f7dcdb7156c6f384053d4734394da69ca0886))
* **config:** add model_context_window_overrides setting ([#340](https://github.com/Soju06/codex-lb/issues/340)) ([04da855](https://github.com/Soju06/codex-lb/commit/04da8553f764646bfcd52d087ea0a20a91c3995a))
* enable import-without-overwrite by default ([#362](https://github.com/Soju06/codex-lb/issues/362)) ([af9af6d](https://github.com/Soju06/codex-lb/commit/af9af6db3893e691842a8af43892adda4f9e9ccf))


### Bug Fixes

* **dashboard:** clarify donut usage breakdown ([#344](https://github.com/Soju06/codex-lb/issues/344)) ([87af885](https://github.com/Soju06/codex-lb/commit/87af8852c5d2e8bd3fdfe9d6e207745be7408c9c))
* **dashboard:** restore capacity-based usage donut totals ([#336](https://github.com/Soju06/codex-lb/issues/336)) ([1bcdcaa](https://github.com/Soju06/codex-lb/commit/1bcdcaacc1a51d3ce4f794b479383f6a9fe1158a))


### Documentation

* add comprehensive docstrings to select_account in logic.py ([#350](https://github.com/Soju06/codex-lb/issues/350)) ([36a4e7c](https://github.com/Soju06/codex-lb/commit/36a4e7cbd70fdb95d772d16aeded35ec1ae9a80d))
* add Daeroni as a contributor for doc ([#356](https://github.com/Soju06/codex-lb/issues/356)) ([15c4e54](https://github.com/Soju06/codex-lb/commit/15c4e54087089092478aaafe4bbfb6390fac0d84))
* add embogomolov as a contributor for code, and test ([#361](https://github.com/Soju06/codex-lb/issues/361)) ([d82cdf4](https://github.com/Soju06/codex-lb/commit/d82cdf4cdc8fd42ea5dfc3b43455ad857ab5421e))
* add Felix201209 as a contributor for code ([#360](https://github.com/Soju06/codex-lb/issues/360)) ([5e8cf21](https://github.com/Soju06/codex-lb/commit/5e8cf214f8e8ce8c516e15f7f3545cab6807aa7c))
* add Felix201209 as a contributor for doc ([#357](https://github.com/Soju06/codex-lb/issues/357)) ([6a7b8b2](https://github.com/Soju06/codex-lb/commit/6a7b8b27af6cc23b3f1a19802cc7b377489b2f49))

## [1.11.0](https://github.com/Soju06/codex-lb/compare/v1.10.1...v1.11.0) (2026-04-06)


### Features

* **accounts:** add refreshable browser OAuth link ([#316](https://github.com/Soju06/codex-lb/issues/316)) ([aeaf106](https://github.com/Soju06/codex-lb/commit/aeaf106a507b3b82ff305184ffae114faecf74f6))
* **dashboard:** add selectable overview timeframes ([#319](https://github.com/Soju06/codex-lb/issues/319)) ([d8d812f](https://github.com/Soju06/codex-lb/commit/d8d812f57f1463d8512dd6ac659f446e76bc5f94))
* deterministic failover & soft drain ([#328](https://github.com/Soju06/codex-lb/issues/328)) ([fc77c76](https://github.com/Soju06/codex-lb/commit/fc77c7604af6ed4d621fd4e7a8435507e0f3e21e))
* **v1-usage:** add credit-based Codex override windows ([#304](https://github.com/Soju06/codex-lb/issues/304)) ([6c3c556](https://github.com/Soju06/codex-lb/commit/6c3c5564c530d0670995577882038a00f5b46f8b))


### Bug Fixes

* **api:** for /backend-api/codex/model, return it in codex format ([#331](https://github.com/Soju06/codex-lb/issues/331)) ([c141a8a](https://github.com/Soju06/codex-lb/commit/c141a8ac963ebe25ed8e82ed7b9ab3057e4c083a))
* avoid Windows startup crash in memory monitor and add manual reg… ([#329](https://github.com/Soju06/codex-lb/issues/329)) ([5c2d26e](https://github.com/Soju06/codex-lb/commit/5c2d26e8f11abf5bdaed13aed7904f097cc18e3f))
* **dashboard:** show remaining totals in usage donuts ([#303](https://github.com/Soju06/codex-lb/issues/303)) ([7827941](https://github.com/Soju06/codex-lb/commit/78279417c1557753a93001a6586997fb204fe18d))
* **helm:** disable service links and use fully qualified image names ([#321](https://github.com/Soju06/codex-lb/issues/321)) ([c54edee](https://github.com/Soju06/codex-lb/commit/c54edeefa00b4271f6f80270462bb8ddcade5e92))
* **helm:** one-click external database setup improvements ([#322](https://github.com/Soju06/codex-lb/issues/322)) ([4c3c945](https://github.com/Soju06/codex-lb/commit/4c3c9453a48aaced5e023447446da00d6843c7cf))


### Documentation

* add Daltonganger as a contributor for bug ([#332](https://github.com/Soju06/codex-lb/issues/332)) ([1c8a7e5](https://github.com/Soju06/codex-lb/commit/1c8a7e5633b55dadeb8ccb2ae3791a23787b3a9f))
* add L1st3r as a contributor for bug ([#335](https://github.com/Soju06/codex-lb/issues/335)) ([05a77d8](https://github.com/Soju06/codex-lb/commit/05a77d857ec90b101feee675a1dfb20f556b0188))
* add mhughdo as a contributor for code, and test ([#333](https://github.com/Soju06/codex-lb/issues/333)) ([0fc01f6](https://github.com/Soju06/codex-lb/commit/0fc01f676fe826f6228140c529e75ca1e31076c2))
* add salwinh as a contributor for code, and test ([#334](https://github.com/Soju06/codex-lb/issues/334)) ([7fed142](https://github.com/Soju06/codex-lb/commit/7fed14284a0c6025cf615856b6ca123b2d8cf463))

## [1.10.1](https://github.com/Soju06/codex-lb/compare/v1.10.0...v1.10.1) (2026-04-03)


### Bug Fixes

* **ci:** lowercase Trivy image-ref and bump all actions to latest ([3b94de4](https://github.com/Soju06/codex-lb/commit/3b94de4457a93b2ff220a33ea9b7a164c02e0b37))
* **ci:** use exact tag v8.0.0 for setup-uv (no v8 major tag exists) ([c657c91](https://github.com/Soju06/codex-lb/commit/c657c91bf26b4d99bb783e7e4f3b4268d0a4028f))


### Documentation

* add L1st3r as a contributor for code, and test ([#318](https://github.com/Soju06/codex-lb/issues/318)) ([d0ff5a7](https://github.com/Soju06/codex-lb/commit/d0ff5a71212132f64ecf4e3b594059a7d648f45a))
* external DB secrets guide, ServiceMonitor alternatives, production deployment guide ([#315](https://github.com/Soju06/codex-lb/issues/315)) ([8d558f6](https://github.com/Soju06/codex-lb/commit/8d558f6a9b3beafcbca36c92ba694f099c9ca115))

## [1.10.0](https://github.com/Soju06/codex-lb/compare/v1.9.0...v1.10.0) (2026-04-02)


### Features

* **helm:** expose all caching subsystems in chart values ([cd39073](https://github.com/Soju06/codex-lb/commit/cd39073c4f2b9f086a00bf84c9cd80af27cc194a))


### Bug Fixes

* **ci:** lowercase GHCR owner in Helm OCI push ([03c14f6](https://github.com/Soju06/codex-lb/commit/03c14f61e132c81f483dd21f977e7f0dd32be083))
* **helm:** harden defaults for multi-replica and streaming deployments ([70a348e](https://github.com/Soju06/codex-lb/commit/70a348e80bc6f46ec616e3ff497f056277049156))
* **helm:** improve cache locality and align backpressure with capacity ([6c17201](https://github.com/Soju06/codex-lb/commit/6c1720189416da41a5c7c979ec8b523f0218c46a))


### Documentation

* **helm:** replace local-path install with OCI registry commands ([55ddeb7](https://github.com/Soju06/codex-lb/commit/55ddeb7300d6a1780ec748b3e1d940613333ab69))

## [1.9.0](https://github.com/Soju06/codex-lb/compare/v1.8.3...v1.9.0) (2026-04-02)


### Features

* add a "API" page to see details of the API keys ([#269](https://github.com/Soju06/codex-lb/issues/269)) ([938c734](https://github.com/Soju06/codex-lb/commit/938c7344b2cfc62ecbc7519abf60b04f9ddf9fcd))
* add stickysession selection box to select multiple sessions too be deleted ([#286](https://github.com/Soju06/codex-lb/issues/286)) ([c64b860](https://github.com/Soju06/codex-lb/commit/c64b8604afcf3afcdac040fed823a51b95cb4955))
* **api-keys:** add per-key enforced service tier ([#288](https://github.com/Soju06/codex-lb/issues/288)) ([cc851a5](https://github.com/Soju06/codex-lb/commit/cc851a5eedf8375f4df7e2a909d28b48023f08c4))
* **api-keys:** add self-service /v1/usage endpoint ([#295](https://github.com/Soju06/codex-lb/issues/295)) ([652f600](https://github.com/Soju06/codex-lb/commit/652f60080109ea1ac25f4a0d2bc5124f9587ca08))
* **balancer:** add capacity-weighted routing for tier-aware load distribution ([#297](https://github.com/Soju06/codex-lb/issues/297)) ([fa8eab4](https://github.com/Soju06/codex-lb/commit/fa8eab4eb6844e9b737d705327ea6b926cc49419))


### Bug Fixes

* **balancer:** trust usage data over stale runtime_reset for early quota resets ([#289](https://github.com/Soju06/codex-lb/issues/289)) ([a269b37](https://github.com/Soju06/codex-lb/commit/a269b3769a6a115921e3d54f9b32b535f9bb2f2b))
* **chat:** prevent duplicated tool-call arguments in chat completions ([#287](https://github.com/Soju06/codex-lb/issues/287)) ([41ceb4f](https://github.com/Soju06/codex-lb/commit/41ceb4f24d07cacfff9f8b21dad50c4458414278))
* **deploy:** restore Docker auto-migration, cache/rate-limiter fixes, Helm/K8s CI/CD ([#274](https://github.com/Soju06/codex-lb/issues/274)) ([16391ae](https://github.com/Soju06/codex-lb/commit/16391aec7c76096fb20218e353731d44a9cbc4f8))
* **docker:** resolve distroless ARM64 build by detecting arch-specific lib paths ([b21d4bd](https://github.com/Soju06/codex-lb/commit/b21d4bd498714aac3ab785c361008a3f2238b688))
* prevent sticky session thrashing when all accounts exceed budget threshold ([#279](https://github.com/Soju06/codex-lb/issues/279)) ([502db37](https://github.com/Soju06/codex-lb/commit/502db371232d6fc905985c140b0b80d96472aaea))
* **proxy:** resolve k8s-era TC regressions ([#290](https://github.com/Soju06/codex-lb/issues/290)) ([020784a](https://github.com/Soju06/codex-lb/commit/020784a38b731381e05e4c8fef7505525c60fd84))
* **tests:** stabilize proxy retry logging assertions ([0f86737](https://github.com/Soju06/codex-lb/commit/0f867376df870516551416b3df650adedd85ed05))


### Performance Improvements

* **usage:** replace DISTINCT ON with lateral join in latest_by_account ([#277](https://github.com/Soju06/codex-lb/issues/277)) ([8be87a6](https://github.com/Soju06/codex-lb/commit/8be87a64f1576f770b11de171f947b68e74420b3))


### Documentation

* add Daltonganger as a contributor for code, and test ([#298](https://github.com/Soju06/codex-lb/issues/298)) ([7f17d72](https://github.com/Soju06/codex-lb/commit/7f17d72ecfd26aa20877c4d6ec37f71417e48897))

## [1.8.3](https://github.com/Soju06/codex-lb/compare/v1.8.2...v1.8.3) (2026-03-30)


### Bug Fixes

* **proxy:** complete cache-locality fix for prompt cache hit rate restoration ([#273](https://github.com/Soju06/codex-lb/issues/273)) ([aa971fa](https://github.com/Soju06/codex-lb/commit/aa971fa96c6789f079aa98c67205e1263f3c7598))

## [1.8.2](https://github.com/Soju06/codex-lb/compare/v1.8.1...v1.8.2) (2026-03-26)


### Bug Fixes

* **api-keys:** normalize timezone-aware expirations before persistence ([#249](https://github.com/Soju06/codex-lb/issues/249)) ([abf96f8](https://github.com/Soju06/codex-lb/commit/abf96f85a265cf3d45eed7f47ecfb10de6979b01))
* graph do not render when primary = [], even secondary have data ([#253](https://github.com/Soju06/codex-lb/issues/253)) ([98434c4](https://github.com/Soju06/codex-lb/commit/98434c491698747c5c0dbb69f2f4c471affdd86a))
* **middleware:** handle disconnects and body read failures ([#263](https://github.com/Soju06/codex-lb/issues/263)) ([8188c31](https://github.com/Soju06/codex-lb/commit/8188c31110b7e284a97d83777728ed54b7e83593))


### Documentation

* add huzky-v as a contributor for question, and maintenance ([#257](https://github.com/Soju06/codex-lb/issues/257)) ([337db69](https://github.com/Soju06/codex-lb/commit/337db69b7a138f43cae4dd857dd08196d06e4cff))
* add yigitkonur as a contributor for bug, and code ([#258](https://github.com/Soju06/codex-lb/issues/258)) ([a5ffdf3](https://github.com/Soju06/codex-lb/commit/a5ffdf307f161672f74bd44e6ccbd286bbbe8faa))

## [1.8.1](https://github.com/Soju06/codex-lb/compare/v1.8.0...v1.8.1) (2026-03-22)


### Documentation

* add ink-splatters as a contributor for code, and bug ([#247](https://github.com/Soju06/codex-lb/issues/247)) ([eb968b9](https://github.com/Soju06/codex-lb/commit/eb968b9d53b8fdd856f36d07714c93b4eb7dd61f))

## [1.8.0](https://github.com/Soju06/codex-lb/compare/v1.7.0...v1.8.0) (2026-03-21)


### Features

* **proxy:** split service tier logging and pricing ([#238](https://github.com/Soju06/codex-lb/issues/238)) ([04c9304](https://github.com/Soju06/codex-lb/commit/04c93044aa061051d0ea404795078e44b6241360))


### Bug Fixes

* fail closed when HTTP bridge loses previous_response continuity ([#239](https://github.com/Soju06/codex-lb/issues/239)) ([a87e0ca](https://github.com/Soju06/codex-lb/commit/a87e0ca342981263d33668d97eac5cdc9c86842b))
* improve native Codex websocket parity ([#242](https://github.com/Soju06/codex-lb/issues/242)) ([fb0e759](https://github.com/Soju06/codex-lb/commit/fb0e7595f46984d26c97a761dd339af4ade83223))
* **proxy:** support desktop Codex originators ([#240](https://github.com/Soju06/codex-lb/issues/240)) ([ac38bd1](https://github.com/Soju06/codex-lb/commit/ac38bd186dd4eb51947ad9b7e83ecb6addd6ca99))
* tighten dashboard database indexes ([#241](https://github.com/Soju06/codex-lb/issues/241)) ([f2469a2](https://github.com/Soju06/codex-lb/commit/f2469a2b8102dd1efe7f4948ee1e82d461f30e93))

## [1.7.0](https://github.com/Soju06/codex-lb/compare/v1.6.3...v1.7.0) (2026-03-20)


### Features

* add GPT-5.4 mini pricing ([#234](https://github.com/Soju06/codex-lb/issues/234)) ([3236119](https://github.com/Soju06/codex-lb/commit/323611940387057cc70e474219240c225b40d33b))


### Bug Fixes

* bridge backend HTTP responses through websocket sessions ([#236](https://github.com/Soju06/codex-lb/issues/236)) ([2723d97](https://github.com/Soju06/codex-lb/commit/2723d9720af184cd875de8ca3d5ed8d89171c30c))

## [1.6.3](https://github.com/Soju06/codex-lb/compare/v1.6.2...v1.6.3) (2026-03-19)


### Bug Fixes

* preserve v1 responses session continuity over HTTP ([#232](https://github.com/Soju06/codex-lb/issues/232)) ([7ba5b75](https://github.com/Soju06/codex-lb/commit/7ba5b751f90e619bb396afa1ed650d837bba9308))

## [1.6.2](https://github.com/Soju06/codex-lb/compare/v1.6.1...v1.6.2) (2026-03-19)


### Bug Fixes

* **proxy:** restore token cache affinity routing ([#228](https://github.com/Soju06/codex-lb/issues/228)) ([ab8f820](https://github.com/Soju06/codex-lb/commit/ab8f820f2e8adbfb0c1f9ebc43c17acd4333441c))

## [1.6.1](https://github.com/Soju06/codex-lb/compare/v1.6.0...v1.6.1) (2026-03-18)


### Bug Fixes

* clarify account quota labels and dashboard masking ([#215](https://github.com/Soju06/codex-lb/issues/215)) ([ec00fa8](https://github.com/Soju06/codex-lb/commit/ec00fa84071976a5b6484bb819975dbd1ff5d4f2))
* **dashboard:** cap primary donut remaining by secondary absolute credits ([#222](https://github.com/Soju06/codex-lb/issues/222)) ([d0e286a](https://github.com/Soju06/codex-lb/commit/d0e286af931e1d7bbe7c62583857c34ae611b57d))
* **proxy:** add transient 500 retry with same-account affinity and failover ([#225](https://github.com/Soju06/codex-lb/issues/225)) ([c1ed531](https://github.com/Soju06/codex-lb/commit/c1ed531a3d58003e00ca5dff562bc761ef93fc48))
* **proxy:** preserve sticky sessions during temporary account unavailability ([#226](https://github.com/Soju06/codex-lb/issues/226)) ([68b3bc0](https://github.com/Soju06/codex-lb/commit/68b3bc08a24fbb5914776a689996950ce29f502f))


### Documentation

* add minpeter as a contributor for code, and test ([#223](https://github.com/Soju06/codex-lb/issues/223)) ([3b2c1d4](https://github.com/Soju06/codex-lb/commit/3b2c1d406d2aaff5e9b941d89169dfad8f5e4002))

## [1.6.0](https://github.com/Soju06/codex-lb/compare/v1.5.3...v1.6.0) (2026-03-18)


### Features

* **proxy:** improve token cache affinity for codex and v1/responses endpoints ([#220](https://github.com/Soju06/codex-lb/issues/220)) ([dfc3aa7](https://github.com/Soju06/codex-lb/commit/dfc3aa714e0ec8ae4b6443abc262795875926320))


### Bug Fixes

* move the trend back to secondary instead of primary for free accounts ([#190](https://github.com/Soju06/codex-lb/issues/190)) ([944ea93](https://github.com/Soju06/codex-lb/commit/944ea93db600b004e1ff8df29397e47114af65b9))
* the account page select param is not respected ([#198](https://github.com/Soju06/codex-lb/issues/198)) ([6036184](https://github.com/Soju06/codex-lb/commit/6036184af2696dadc157bc6590bcc9e95d183177))

## [1.5.3](https://github.com/Soju06/codex-lb/compare/v1.5.2...v1.5.3) (2026-03-13)


### Bug Fixes

* **proxy:** match Codex CLI header fingerprint for transcribe upstream requests ([#199](https://github.com/Soju06/codex-lb/issues/199)) ([2a89631](https://github.com/Soju06/codex-lb/commit/2a8963143515da25bf718ede913fac14dbd918ee))


### Documentation

* add huzky-v as a contributor for code, and bug ([#201](https://github.com/Soju06/codex-lb/issues/201)) ([d1410c6](https://github.com/Soju06/codex-lb/commit/d1410c60a99e8b36c2464412c0e1b5db50f01914))

## [1.5.2](https://github.com/Soju06/codex-lb/compare/v1.5.1...v1.5.2) (2026-03-13)


### Bug Fixes

* **proxy:** close stream immediately after terminal SSE events ([#196](https://github.com/Soju06/codex-lb/issues/196)) ([dcf1ae3](https://github.com/Soju06/codex-lb/commit/dcf1ae3675346d75b571a29644c2722f776dc436))

## [1.5.1](https://github.com/Soju06/codex-lb/compare/v1.5.0...v1.5.1) (2026-03-13)


### Bug Fixes

* **proxy:** raise timeout defaults and remove getattr anti-pattern ([#193](https://github.com/Soju06/codex-lb/issues/193)) ([77dbc8a](https://github.com/Soju06/codex-lb/commit/77dbc8a123c5ef3db122923d3a80d3e5b5e86ce2))

## [1.5.0](https://github.com/Soju06/codex-lb/compare/v1.4.1...v1.5.0) (2026-03-13)


### Features

* **frontend:** add privacy email blur toggle ([#180](https://github.com/Soju06/codex-lb/issues/180)) ([356edcb](https://github.com/Soju06/codex-lb/commit/356edcbb7f0624e71a10035315b71577c02e73d3))
* **proxy:** add upstream websocket transport control ([#189](https://github.com/Soju06/codex-lb/issues/189)) ([fb6b6cf](https://github.com/Soju06/codex-lb/commit/fb6b6cf616319fc4b72b0200e31499c84cb5c34a))
* **responses:** add websocket transport and request log tracing ([#169](https://github.com/Soju06/codex-lb/issues/169)) ([ceb1746](https://github.com/Soju06/codex-lb/commit/ceb17465d12186e19bff4e9ea984e482dd109f8b))


### Bug Fixes

* **proxy:** decouple stream duration from proxy request budget ([#187](https://github.com/Soju06/codex-lb/issues/187)) ([aa65e97](https://github.com/Soju06/codex-lb/commit/aa65e97d6f9f2c5014e4d032a7d81b3e8af8d618))
* **proxy:** preserve dedicated responses compact contract ([#175](https://github.com/Soju06/codex-lb/issues/175)) ([7442743](https://github.com/Soju06/codex-lb/commit/7442743662c9a6889507d339adebf0388d9761e6))
* **ui:** the label color in the trend does not show on dark mode ([#188](https://github.com/Soju06/codex-lb/issues/188)) ([8e62c4a](https://github.com/Soju06/codex-lb/commit/8e62c4ad724005df414cb7fa06becda00da8e807))


### Documentation

* add flokosti96 as a contributor for code, and test ([#192](https://github.com/Soju06/codex-lb/issues/192)) ([c2b105a](https://github.com/Soju06/codex-lb/commit/c2b105a3e545838e6b791692782c49f767e77647))

## [1.4.1](https://github.com/Soju06/codex-lb/compare/v1.4.0...v1.4.1) (2026-03-12)


### Bug Fixes

* **db:** fail fast on startup schema drift ([#174](https://github.com/Soju06/codex-lb/issues/174)) ([b7086b9](https://github.com/Soju06/codex-lb/commit/b7086b9f79f63d99d103ba6bf952f97b20137bb4))
* **proxy:** add sticky session controls and cleanup ([#176](https://github.com/Soju06/codex-lb/issues/176)) ([1116b3f](https://github.com/Soju06/codex-lb/commit/1116b3f73c54161b55e99dbd66cba1a189d67197))
* **proxy:** canonicalize additional quota routing ([#182](https://github.com/Soju06/codex-lb/issues/182)) ([b33264f](https://github.com/Soju06/codex-lb/commit/b33264f8d44f8619d8ba0fcbf763f064390ec1e3))


### Documentation

* add defin85 as a contributor for bug, and test ([#184](https://github.com/Soju06/codex-lb/issues/184)) ([ecad9e4](https://github.com/Soju06/codex-lb/commit/ecad9e4ae3c0346b9f5dad5fb59f00146f5aa2d9))

## [1.4.0](https://github.com/Soju06/codex-lb/compare/v1.3.2...v1.4.0) (2026-03-11)


### Features

* **proxy:** bound request latency across proxy paths ([#178](https://github.com/Soju06/codex-lb/issues/178)) ([3ca7124](https://github.com/Soju06/codex-lb/commit/3ca71249b20971f0f9d3ab86fe45d8d5bbf2ccaa))


### Bug Fixes

* **proxy:** route gated models by additional usage ([#173](https://github.com/Soju06/codex-lb/issues/173)) ([73bf90c](https://github.com/Soju06/codex-lb/commit/73bf90cc477628e780a95c5e22c09406f3d7c62d))

## [1.3.2](https://github.com/Soju06/codex-lb/compare/v1.3.1...v1.3.2) (2026-03-10)


### Bug Fixes

* **db:** add migration to normalize postgresql enum value casing ([#170](https://github.com/Soju06/codex-lb/issues/170)) ([e597fd6](https://github.com/Soju06/codex-lb/commit/e597fd6af983481acfdbe489bbd73bb39a2d6b7c))

## [1.3.1](https://github.com/Soju06/codex-lb/compare/v1.3.0...v1.3.1) (2026-03-10)


### Bug Fixes

* **proxy:** avoid refresh blocking and dedupe stale refreshes ([#162](https://github.com/Soju06/codex-lb/issues/162)) ([3b2fbd5](https://github.com/Soju06/codex-lb/commit/3b2fbd526711dee3eb09a60321a8972fe33baefd))
* **proxy:** decouple usage refresh from request selection ([#155](https://github.com/Soju06/codex-lb/issues/155)) ([dddd961](https://github.com/Soju06/codex-lb/commit/dddd961555727fa529b16750bc65eea49e6bbef8))
* safe line rendering, additional quotas relocation, and screenshot updates ([#166](https://github.com/Soju06/codex-lb/issues/166)) ([a1c788d](https://github.com/Soju06/codex-lb/commit/a1c788d612860c23eafe75a75d5ebdba5dc3ef52))


### Documentation

* add defin85 as a contributor for code ([#168](https://github.com/Soju06/codex-lb/issues/168)) ([703a2c9](https://github.com/Soju06/codex-lb/commit/703a2c92fb97fa408f057c8152dca805177d9fa1))

## [1.3.0](https://github.com/Soju06/codex-lb/compare/v1.2.0...v1.3.0) (2026-03-10)


### Features

* additional rate limits (Spark quotas), EWMA depletion indicator, and quotas UI ([#151](https://github.com/Soju06/codex-lb/issues/151)) ([13cc1ce](https://github.com/Soju06/codex-lb/commit/13cc1cee7ac19c032e9ffbdef820d02b4e400573))
* **db:** optimize SQLite startup and query paths ([#145](https://github.com/Soju06/codex-lb/issues/145)) ([316e9b6](https://github.com/Soju06/codex-lb/commit/316e9b69ee250d4b1af84eb360d297f7e99b932d))
* **proxy:** add upstream request tracing ([#144](https://github.com/Soju06/codex-lb/issues/144)) ([c530d24](https://github.com/Soju06/codex-lb/commit/c530d248dd268abb0466ddba55abbc8176c99dbb))


### Bug Fixes

* **proxy:** add request logging to compact and transcribe paths ([#153](https://github.com/Soju06/codex-lb/issues/153)) ([368853a](https://github.com/Soju06/codex-lb/commit/368853a87efaede5cd8ae826fb67f6dd7c5fc8f6))
* **proxy:** align compact retry account header after refresh ([#150](https://github.com/Soju06/codex-lb/issues/150)) ([b7aaef0](https://github.com/Soju06/codex-lb/commit/b7aaef03901fcf618a1dcded2aa6b19ef4c863bd))
* **proxy:** match Codex CLI compact timeout defaults ([#160](https://github.com/Soju06/codex-lb/issues/160)) ([799791c](https://github.com/Soju06/codex-lb/commit/799791cd4bb52211bfd442aa9334a845a4d65014))
* **proxy:** preserve v1 prompt cache affinity ([#161](https://github.com/Soju06/codex-lb/issues/161)) ([855c92e](https://github.com/Soju06/codex-lb/commit/855c92e03810c5adf9cf476325e41df22991a37a))
* **proxy:** scope codex session routing affinity ([#143](https://github.com/Soju06/codex-lb/issues/143)) ([28411b2](https://github.com/Soju06/codex-lb/commit/28411b2ef8a913eb92f13146cb7882921904045d))
* **proxy:** skip error backoff for transient upstream 5xx errors ([#152](https://github.com/Soju06/codex-lb/issues/152)) ([9819c0b](https://github.com/Soju06/codex-lb/commit/9819c0babb3796659ed86b62d673a8172cf185d7))


### Documentation

* add aaiyer as a contributor for bug, code, and test ([#149](https://github.com/Soju06/codex-lb/issues/149)) ([270d152](https://github.com/Soju06/codex-lb/commit/270d152fb017b1d8df1a732c19afca29b128c57b))
* **agents:** remove invalid deployment topology ([165d221](https://github.com/Soju06/codex-lb/commit/165d2216ddcacda237180c3c8dd81bff80225d14))
* **readme:** update opencode provider setup ([064efd9](https://github.com/Soju06/codex-lb/commit/064efd905b118e69b23a59eea2214c0c716f5083))

## [1.2.0](https://github.com/Soju06/codex-lb/compare/v1.1.1...v1.2.0) (2026-03-08)


### Features

* add manual OAuth callback URL paste for remote server deployments ([#136](https://github.com/Soju06/codex-lb/issues/136)) ([7651336](https://github.com/Soju06/codex-lb/commit/7651336a4ab867e06784f6b307666e5488dab259))
* enforce model/effort per API key and add real usage+cost visibility in settings; fixes; layout ([#135](https://github.com/Soju06/codex-lb/issues/135)) ([f014136](https://github.com/Soju06/codex-lb/commit/f014136fc9cf3c63cf6a1567c7f7f0967fb9af7a))
* **proxy:** support service_tier forwarding ([#137](https://github.com/Soju06/codex-lb/issues/137)) ([8bde95a](https://github.com/Soju06/codex-lb/commit/8bde95a33445149a4310a71f10d494d1c62bf7fc))


### Bug Fixes

* **app-header:** apply desktop nav pill classes to NavLink ([#133](https://github.com/Soju06/codex-lb/issues/133)) ([c6b801e](https://github.com/Soju06/codex-lb/commit/c6b801e3e5c8ce90326f6c145c8914d1f036fe0e))
* **proxy:** finalize v1 responses non-stream reservations ([#146](https://github.com/Soju06/codex-lb/issues/146)) ([a8ebe6c](https://github.com/Soju06/codex-lb/commit/a8ebe6cd6612417d90750b9c72d0046875bc1f1d))
* **proxy:** preserve v1 response reasoning output ([#138](https://github.com/Soju06/codex-lb/issues/138)) ([0327279](https://github.com/Soju06/codex-lb/commit/032727968628610617b72925d7c76f68c9c8ef67))
* **usage:** avoid deactivating accounts on usage 403 ([#147](https://github.com/Soju06/codex-lb/issues/147)) ([fec1256](https://github.com/Soju06/codex-lb/commit/fec1256010ffb0b7318e9eef933345b0fcd6023a))


### Documentation

* add mws-weekend-projects as a contributor for code, and test ([#141](https://github.com/Soju06/codex-lb/issues/141)) ([7cbb181](https://github.com/Soju06/codex-lb/commit/7cbb181da441ec38251b9d370fe5c1d6050cd921))
* add quangdo126 as a contributor for code, and test ([#142](https://github.com/Soju06/codex-lb/issues/142)) ([b44f63d](https://github.com/Soju06/codex-lb/commit/b44f63d16b984ad7c420607aa65711f16c63bb21))
* add xCatalitY as a contributor for code, and test ([#139](https://github.com/Soju06/codex-lb/issues/139)) ([c68231b](https://github.com/Soju06/codex-lb/commit/c68231bdfbd5ed5ebef7ed394981318505f8969b))

## [1.1.1](https://github.com/Soju06/codex-lb/compare/v1.1.0...v1.1.1) (2026-03-03)


### Bug Fixes

* **responses:** strip unsupported safety_identifier before upstream ([#130](https://github.com/Soju06/codex-lb/issues/130)) ([528e7fd](https://github.com/Soju06/codex-lb/commit/528e7fd85152f8e6f39c5551b5ae085e90935356))

## [1.1.0](https://github.com/Soju06/codex-lb/compare/v1.0.4...v1.1.0) (2026-03-02)


### Features

* **codex-review:** add re-review loop with convergence termination ([a4e0832](https://github.com/Soju06/codex-lb/commit/a4e08326ebe8e5431d9a012e4608e75811add0c6))
* **db:** adopt timestamp alembic revisions with auto remap ([#123](https://github.com/Soju06/codex-lb/issues/123)) ([57e840c](https://github.com/Soju06/codex-lb/commit/57e840c37e9327726ddf9fc5acad10a0e12b670e))
* migrate firewall module and React dashboard page ([#84](https://github.com/Soju06/codex-lb/issues/84)) ([a35348a](https://github.com/Soju06/codex-lb/commit/a35348a0e5b1b40c573aa24aaf866b7e74dd4042))
* **proxy:** add transcription compatibility routes ([#111](https://github.com/Soju06/codex-lb/issues/111)) ([0b591df](https://github.com/Soju06/codex-lb/commit/0b591df57989b74004a345cb2ced630b8241b9f2))


### Bug Fixes

* **app-routing:** add routing strategy setting and fix true round-robin runtime rotation ([#100](https://github.com/Soju06/codex-lb/issues/100)) ([df4cceb](https://github.com/Soju06/codex-lb/commit/df4cceb695e20d629d2b2655e547ccff4df87fae))
* **oauth-ui:** start device polling immediately after device start ([#108](https://github.com/Soju06/codex-lb/issues/108)) ([faf3535](https://github.com/Soju06/codex-lb/commit/faf3535de528b3cd45ce5544540becf44c72ff37))
* **responses:** strip unsupported prompt params before upstream ([#128](https://github.com/Soju06/codex-lb/issues/128)) ([0f50c6f](https://github.com/Soju06/codex-lb/commit/0f50c6f11d5739b5e66badec45d50391f69c2760))
* **round-robin:** harden runtime locking and per-app balancer state ([#112](https://github.com/Soju06/codex-lb/issues/112)) ([7e5df87](https://github.com/Soju06/codex-lb/commit/7e5df8799598d4ef22efc1ff87ac40aaf258725d))


### Documentation

* add DOCaCola as a contributor for bug, test, and doc ([#106](https://github.com/Soju06/codex-lb/issues/106)) ([8fdab9f](https://github.com/Soju06/codex-lb/commit/8fdab9ff301038d1d4a9c6822ad1f66db1cfd498))
* add ink-splatters as a contributor for doc ([#122](https://github.com/Soju06/codex-lb/issues/122)) ([2607cb9](https://github.com/Soju06/codex-lb/commit/2607cb90beb8bd7c0e201b9d32af271e8e9cdc98))
* add joeblack2k as a contributor for code, bug, and test ([#109](https://github.com/Soju06/codex-lb/issues/109)) ([6dfb74a](https://github.com/Soju06/codex-lb/commit/6dfb74a6cde036f341056b25f91f249ebfa02f16))
* add pcy06 as a contributor for code, and test ([#121](https://github.com/Soju06/codex-lb/issues/121)) ([4290fb0](https://github.com/Soju06/codex-lb/commit/4290fb0eb85a8d1102819e4194a02a0bc6c1200f))
* fix codex defaults / add migration note ([#120](https://github.com/Soju06/codex-lb/issues/120)) ([6bfab1c](https://github.com/Soju06/codex-lb/commit/6bfab1c2bc8b2701b2a36f867bdb6975aaf56ac9))
* **git-workflow:** update PR title guidelines and workflow steps ([d88ab86](https://github.com/Soju06/codex-lb/commit/d88ab86e3a655c0d928cc35b275f7a5c1d0bf2dc))
* **git-workflow:** update pushing guidelines for forked PRs ([ef29f71](https://github.com/Soju06/codex-lb/commit/ef29f712ec00358977f10a64e5a4f6a1db3bceff))

## [1.0.4](https://github.com/Soju06/codex-lb/compare/v1.0.3...v1.0.4) (2026-02-20)


### Bug Fixes

* handle free-plan quota quirks (weekly-only windows, stale plan type after upgrade) ([#71](https://github.com/Soju06/codex-lb/issues/71)) ([c5f6ea8](https://github.com/Soju06/codex-lb/commit/c5f6ea8eabe7cbfb81f0f75bac46d398b46bb9d2))
* **proxy:** align message coercion and response mapping with OpenAI API spec ([#87](https://github.com/Soju06/codex-lb/issues/87)) ([d9fee7a](https://github.com/Soju06/codex-lb/commit/d9fee7a2a283c52438a18d9692ed20a7be69623c))
* **proxy:** OpenCode compatibility and better usage ([#86](https://github.com/Soju06/codex-lb/issues/86)) ([c243630](https://github.com/Soju06/codex-lb/commit/c2436307ac59d199aa48b1b1a29c98be6bc9debd))
* support non-overwrite import for same account across multiple team plans ([#72](https://github.com/Soju06/codex-lb/issues/72)) ([82e7cc7](https://github.com/Soju06/codex-lb/commit/82e7cc750a35fe5b200ade2ca210051dfee140ae))


### Documentation

* add azkore as a contributor for code, bug, and test ([#90](https://github.com/Soju06/codex-lb/issues/90)) ([5c3cbb7](https://github.com/Soju06/codex-lb/commit/5c3cbb77c19e2e792784cf1d459507fc8225b003))
* add hhsw2015 as a contributor for bug ([#91](https://github.com/Soju06/codex-lb/issues/91)) ([3262d50](https://github.com/Soju06/codex-lb/commit/3262d5083d43460e684b2acd09a2504bf4501b21))
* add JordxnBN as a contributor for code, bug, and test ([#92](https://github.com/Soju06/codex-lb/issues/92)) ([537b3cf](https://github.com/Soju06/codex-lb/commit/537b3cf9feb85d538202a6b4fd68b81b1a5b800c))

## [1.0.3](https://github.com/Soju06/codex-lb/compare/v1.0.2...v1.0.3) (2026-02-18)


### Bug Fixes

* **proxy:** expose models regardless of supported_in_api ([#82](https://github.com/Soju06/codex-lb/issues/82)) ([aac71d9](https://github.com/Soju06/codex-lb/commit/aac71d9d29632e7d1cc290d980b5b7f178f0dcc3))

## [1.0.2](https://github.com/Soju06/codex-lb/compare/v1.0.1...v1.0.2) (2026-02-18)


### Bug Fixes

* **proxy:** strip forwarded identity headers before upstream ([#78](https://github.com/Soju06/codex-lb/issues/78)) ([9d39486](https://github.com/Soju06/codex-lb/commit/9d394868ba8970809ed836e255bf59ece69e85fb))

## [1.0.1](https://github.com/Soju06/codex-lb/compare/v1.0.0...v1.0.1) (2026-02-18)


### Bug Fixes

* **deps:** add brotli for upstream response decompression ([#77](https://github.com/Soju06/codex-lb/issues/77)) ([52026f2](https://github.com/Soju06/codex-lb/commit/52026f28a1d54069ca9cfa30eea99aee383340e5))


### Documentation

* standardize logo sizes and alignment in README client section ([7e53625](https://github.com/Soju06/codex-lb/commit/7e536252ab10a3cc69349665d70a7fc3107a04c4))
* update README to enhance client logo visibility and improve layout ([2b9851a](https://github.com/Soju06/codex-lb/commit/2b9851afe36889e4ba5211a69d5a6dc19f80716c))

## [1.0.0](https://github.com/Soju06/codex-lb/compare/v0.6.0...v1.0.0) (2026-02-18)


### ⚠ BREAKING CHANGES

* hard-cut migration to Alembic replaces all prior schema history; legacy weeklyToken* API key fields removed; React SPA replaces Jinja dashboard; static MODEL_CATALOG replaced by dynamic upstream model registry with plan-aware routing.

### Features

* password auth, API keys, React frontend, Alembic migrations, dynamic model registry ([#68](https://github.com/Soju06/codex-lb/issues/68)) ([35eb981](https://github.com/Soju06/codex-lb/commit/35eb9817cbd81878ee0dd5ed286094ab76eb189a))


### Bug Fixes

* **proxy:** prevent API key reservation leak on stream retry and compact errors ([#74](https://github.com/Soju06/codex-lb/issues/74)) ([592d47b](https://github.com/Soju06/codex-lb/commit/592d47b3df7b0e8c830d531b5625dcccb9c3f919))

## [0.6.0](https://github.com/Soju06/codex-lb/compare/v0.5.2...v0.6.0) (2026-02-10)


### Features

* **api:** OpenAI compatibility layers for Responses support ([#56](https://github.com/Soju06/codex-lb/issues/56)) ([3e95eb1](https://github.com/Soju06/codex-lb/commit/3e95eb134fc6066c6891830d6dd62a876b4526ee))
* **dashboard:** refactor load path and usage refresh ([#59](https://github.com/Soju06/codex-lb/issues/59)) ([899de74](https://github.com/Soju06/codex-lb/commit/899de74e48c8bace2fbbac92a0f9f6b5c699d15f))
* TOTP AUTH FOR WEB PANEL ([#61](https://github.com/Soju06/codex-lb/issues/61)) ([d05df1e](https://github.com/Soju06/codex-lb/commit/d05df1e6f658f6397c2ddaf7c0297814722839f0)), closes [#62](https://github.com/Soju06/codex-lb/issues/62)


### Documentation

* add dwnmf as a contributor for code, and test ([#63](https://github.com/Soju06/codex-lb/issues/63)) ([26bd133](https://github.com/Soju06/codex-lb/commit/26bd1334e727129a0e51168e222753ce485c737e))
* **openspec:** add context docs policy ([#57](https://github.com/Soju06/codex-lb/issues/57)) ([8a491f8](https://github.com/Soju06/codex-lb/commit/8a491f88637d3b4eb28e24aa5063f495350ecca1))

## [0.5.2](https://github.com/Soju06/codex-lb/compare/v0.5.1...v0.5.2) (2026-02-04)


### Bug Fixes

* **docker:** default data dir in containers ([#52](https://github.com/Soju06/codex-lb/issues/52)) ([e065f80](https://github.com/Soju06/codex-lb/commit/e065f804a8cc1c9ddb1e1076de169c833d8640a6))

## [0.5.1](https://github.com/Soju06/codex-lb/compare/v0.5.0...v0.5.1) (2026-02-03)


### Bug Fixes

* **core:** support gzip/deflate request decompression ([#49](https://github.com/Soju06/codex-lb/issues/49)) ([1db79aa](https://github.com/Soju06/codex-lb/commit/1db79aaef8d65af4b9246fad2b0687be17daba6b))


### Documentation

* add choi138 as a contributor for code, bug, and test ([#50](https://github.com/Soju06/codex-lb/issues/50)) ([80d5aae](https://github.com/Soju06/codex-lb/commit/80d5aaefd5c61ea420fda90744e8ffda69eaecf6))

## [0.5.0](https://github.com/Soju06/codex-lb/compare/v0.4.0...v0.5.0) (2026-01-29)


### Features

* **db:** add configurable pool settings ([#44](https://github.com/Soju06/codex-lb/issues/44)) ([e2e553d](https://github.com/Soju06/codex-lb/commit/e2e553debfac1ab51c691a883b16812db6acdd9e))
* **proxy:** add v1 chat and models endpoints ([#39](https://github.com/Soju06/codex-lb/issues/39)) ([c242304](https://github.com/Soju06/codex-lb/commit/c242304304583821afebb9e2c0b2803012d4a7aa))


### Bug Fixes

* **accounts:** update upsert for duplicate email ([#35](https://github.com/Soju06/codex-lb/issues/35)) ([5f68773](https://github.com/Soju06/codex-lb/commit/5f6877342d81abca82e800dbf0b21458e78cb1d9))
* **core:** support zstd request decompression and modularize middleware ([#42](https://github.com/Soju06/codex-lb/issues/42)) ([d0eebb7](https://github.com/Soju06/codex-lb/commit/d0eebb7b9c8c16b1a1293279db42633ba75b1867))
* **proxy:** use short-lived sessions for streaming ([#38](https://github.com/Soju06/codex-lb/issues/38)) ([cb48757](https://github.com/Soju06/codex-lb/commit/cb48757bfbf66d3fb2598523d66c6b5bda44a55d))
* **usage:** coalesce refresh requests ([#36](https://github.com/Soju06/codex-lb/issues/36)) ([04d8fab](https://github.com/Soju06/codex-lb/commit/04d8fab891236e4d4b6bb46c5219730acbabd822))


### Documentation

* add hhsw2015 as a contributor for maintenance ([#43](https://github.com/Soju06/codex-lb/issues/43)) ([1651968](https://github.com/Soju06/codex-lb/commit/1651968e2c8605190fe8647c755f2ab97a7db3d3))

## [0.4.0](https://github.com/Soju06/codex-lb/compare/v0.3.1...v0.4.0) (2026-01-26)


### Features

* **proxy:** add v1 responses compatibility for OpenCode ([#28](https://github.com/Soju06/codex-lb/issues/28)) ([04d58d2](https://github.com/Soju06/codex-lb/commit/04d58d2430e4ba88f28e9e811f08b628e9a4674c))


### Bug Fixes

* **dashboard:** remove rounding in avgPerHour calculation ([#29](https://github.com/Soju06/codex-lb/issues/29)) ([b432939](https://github.com/Soju06/codex-lb/commit/b432939d6ea832d917658dfdbcb935f88f9e08a6)), closes [#26](https://github.com/Soju06/codex-lb/issues/26)


### Documentation

* add hhsw2015 as a contributor for code, and test ([#31](https://github.com/Soju06/codex-lb/issues/31)) ([a1f0e79](https://github.com/Soju06/codex-lb/commit/a1f0e796e45862e520953f60716d2b5eaab3a0d9))
* add opencode setup guide ([#32](https://github.com/Soju06/codex-lb/issues/32)) ([9330619](https://github.com/Soju06/codex-lb/commit/93306198902e558e6bce89719d7cd6b1e797ddc5))
* add pcy06 as a contributor for doc ([#34](https://github.com/Soju06/codex-lb/issues/34)) ([506b7b1](https://github.com/Soju06/codex-lb/commit/506b7b160b11b558533fafb39793870ceefd9131))

## [0.3.1](https://github.com/Soju06/codex-lb/compare/v0.3.0...v0.3.1) (2026-01-22)


### Documentation

* add Quack6765 as a contributor for design ([7a5ec08](https://github.com/Soju06/codex-lb/commit/7a5ec084b9a8d32c844127739f826a5f83bf1440))
* update .all-contributorsrc ([14ea9da](https://github.com/Soju06/codex-lb/commit/14ea9da361a978a56c4d1f7facefe789193c7b91))
* update README.md ([f283d60](https://github.com/Soju06/codex-lb/commit/f283d60ae359585cd128a965ca6fba2a14249a11))

## [0.3.0](https://github.com/Soju06/codex-lb/compare/v0.2.0...v0.3.0) (2026-01-21)


### Features

* add cached input tokens handling and update related metrics in … ([5bf6609](https://github.com/Soju06/codex-lb/commit/5bf66095b8000ffc8fbdf8d989f60171604f69d3))
* add cached input tokens handling and update related metrics in logs and usage schemas ([c965036](https://github.com/Soju06/codex-lb/commit/c9650367c1a2d14e63e3440788b7cd44b08ebd9a))
* add formatting for cached input tokens metadata in metrics display ([53feaa6](https://github.com/Soju06/codex-lb/commit/53feaa62f7c5c282508f37c3fd42d9af655c2fa9))
* add secondary usage tracking and selection logic for accounts in load balancer ([d66cf69](https://github.com/Soju06/codex-lb/commit/d66cf69b2834b42fefbbfa646d82477f9832fdda))
* add ty type checking and refactors ([41fa811](https://github.com/Soju06/codex-lb/commit/41fa8112ba9b900ffa5dbee3a39d94267e2caa75))
* **app:** add migrations and reasoning effort support ([9eae590](https://github.com/Soju06/codex-lb/commit/9eae5903a08363291e397f983a531ddf325658d7))
* implement dashboard settings for sticky threads and reset preferences ([cd04812](https://github.com/Soju06/codex-lb/commit/cd0481247f0ceffdd92173ea84773960e52a7253))


### Bug Fixes

* **app:** tune sqlite pragmas and usage UI ([a44a4fd](https://github.com/Soju06/codex-lb/commit/a44a4fd6fe5771282a12ee62a34c9be819254322))
* **app:** update effort display format in history ([0796740](https://github.com/Soju06/codex-lb/commit/0796740ab570cf476b2285a615559a9a6318082f))
* **app:** update effort display format to include parentheses ([6fbae96](https://github.com/Soju06/codex-lb/commit/6fbae960f393ff92cae0feb614ca0e811a855851))
* **dashboard:** fallback primary remaining to summary ([02b3d39](https://github.com/Soju06/codex-lb/commit/02b3d39c2b734271af7c420fc52b7e87350177e1))
* **db:** avoid leaked async connection in migration ([9aa1d03](https://github.com/Soju06/codex-lb/commit/9aa1d0395481a96a21db2d0add18ee1753f183b2))
* **db:** use returning for dml checks ([4ec7c7a](https://github.com/Soju06/codex-lb/commit/4ec7c7a6615e6e5852b0865e09184544f09ebedc))
* **ui:** style and label settings checkboxes ([722cad8](https://github.com/Soju06/codex-lb/commit/722cad851706e2784815dad4069902cc95b3f662))


### Documentation

* expand 0.2.0 changelog ([32148dc](https://github.com/Soju06/codex-lb/commit/32148dc2d195cec0dd85f61fc0a13d8cbef24e24))

## [0.2.0](https://github.com/Soju06/codex-lb/compare/v0.1.5...v0.2.0) (2026-01-19)


### Features

* add ty type checking and pre-commit hook
* add health response schema and typed context cleanup


### Bug Fixes

* normalize stored plan types (pro/team/business/enterprise/edu) so accounts no longer show as unknown
* prevent rate-limit status when usage is below 100% by using cooldown/backoff and primary-window quota checks
* surface per-account quota reset times by applying primary/secondary reset windows with fallbacks


### Refactor

* move auth/usage helpers into module boundaries and extract proxy helpers
* tighten typing across services and tests

## [0.1.5](https://github.com/Soju06/codex-lb/compare/v0.1.4...v0.1.5) (2026-01-14)


### Bug Fixes

* align rate-limit backoff and reset handling ([4d59650](https://github.com/Soju06/codex-lb/commit/4d596508e5ad13e68aa6e64f9cb32324bd38f07b))

## [0.1.4](https://github.com/Soju06/codex-lb/compare/v0.1.3...v0.1.4) (2026-01-13)


### Bug Fixes

* **db:** harden session cleanup on cancellation ([dee3916](https://github.com/Soju06/codex-lb/commit/dee3916efa83dedec1d5ad43e1e14950b8c6e4a7))

## [0.1.3](https://github.com/Soju06/codex-lb/compare/v0.1.2...v0.1.3) (2026-01-12)


### Documentation

* use absolute image URLs for PyPI ([5fa65a5](https://github.com/Soju06/codex-lb/commit/5fa65a572980f356738f49be3adf2c62fdc38466))

## [0.1.2](https://github.com/Soju06/codex-lb/compare/v0.1.1...v0.1.2) (2026-01-12)


### Bug Fixes

* sync package __version__ ([3dd97e6](https://github.com/Soju06/codex-lb/commit/3dd97e6397a8ea9d3528c166d1e729936f98f737))

## [0.1.1](https://github.com/Soju06/codex-lb/compare/v0.1.0...v0.1.1) (2026-01-12)


### Bug Fixes

* address lint warnings ([7c3cc06](https://github.com/Soju06/codex-lb/commit/7c3cc06c9a6a9a9a8895c1dd5fcc57b3c0eebdb3))
* reactivate accounts when secondary quota clears ([58a4263](https://github.com/Soju06/codex-lb/commit/58a42630d644559f96f045a96c25d0126810542e))
* skip project install in docker build ([64e9156](https://github.com/Soju06/codex-lb/commit/64e9156075c256ef48c0587ea1abb7cc092b97a5))


### Documentation

* add dashboard hero and accounts view ([3522654](https://github.com/Soju06/codex-lb/commit/3522654fe5d09adbe32895d4b24e8b00faac9dfe))

## [0.1.0](https://github.com/Soju06/codex-lb/releases/tag/v0.1.0) (2026-01-07)


### Bug Fixes

* address lint warnings ([7c3cc06](https://github.com/Soju06/codex-lb/commit/7c3cc06c9a6a9a8895c1dd5fcc57b3c0eebdb3))
* skip project install in docker build ([64e9156](https://github.com/Soju06/codex-lb/commit/64e9156075c256ef48c0587ea1abb7cc092b97a5))
