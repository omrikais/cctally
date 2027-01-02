# Claude and Codex product-parity contract

Issue #294 defines parity as equivalent user outcomes with truthful provider
semantics. It does not mean relabeling one provider's data as the other's, or
inventing a zero value for an unavailable capability. S0 fixed the contract;
S1 supplies the physical ingest foundation, S2 ships native quota
interpretation and lifecycle, S4 ships the dashboard's source-aware backend read
model, S5 ships the visible React source selector and source-labelled sharing
controls over that backend, and S6 now ships the Codex conversation
normalization and assembly kernel layer (title, dedup, item/thread grouping,
cost attribution, outline, browse/facets, search) behind a provider-neutral
dispatch. S7 now exposes that layer through the dual-form conversation routes,
the source-aware transcript CLI, qualified export/anonymization, payload
readback, and the qualified live-tail with Codex child discovery. S8 now ships
the native React Claude/Codex/All conversation workspace, qualified reading
position and navigation, and truthful mixed-provider comparison/export. S9 certification is complete on the exact tree recorded in issue #322; the
executable acceptance matrix contains no deferred outcome.

## S3 provider-aware CLI analytics

S3 supports provider-aware CLI and share analytics for `project`, `diff`,
`range-cost`, `cache-report`, and `report`. Flat leaves accept `--source
{claude,codex,all}` and default to the byte-compatible Claude path. Fixed
`cctally claude|codex|antigravity <leaf>` forms share the parser/handler but pin their
source, and omit `--source` and the options that their provider cannot use
([Provider commands](cli-contract.md#provider-commands)). `all` is flat-only and preserves
ordered Claude/Codex sections. "Rejected" in this table is what the flat command does; the fixed form does not offer the option.

| Area | Claude | Codex | `--source all` |
|---|---|---|---|
| `--speed` | Non-`auto` rejected | Applies | Codex leg only |
| `project --weeks` | Subscription weeks | Configured calendar weeks | One resolved calendar interval for both |
| `project --sort used` | Applies | Rejected | Rejected |
| `diff --only cache` / `token-reuse` | Cache / token-reuse rejected | Cache rejected / token reuse applies | Separate Claude cache and Codex reuse sections |
| `range-cost --mode` | Applies | Non-default rejected | Claude leg only |
| `cache-report --anomaly-*`, `--no-anomaly` | Applies | Non-default rejected | Claude leg only |
| `cache-report --sort reuse` | Rejected | Cached-input-percent descending | Codex leg only |
| `report` | Subscription-week trend | Native logical-limit/reset series | Separate sections; no combined report |

**Antigravity (#1144 S1).** `project`, `diff`, `range-cost`, `cache-report` and `explain` also accept `--source antigravity`, and their `--source all` legs are Claude, Codex and Antigravity, in that order (`explain` adds a third `results[]` entry). `report` takes `--source antigravity` since #1145 S2, and `cctally antigravity report` is its fixed form: one row per Antigravity quota cycle, with `$ / 1%` withheld and typed, and `report --source all` adds an Antigravity section only when Antigravity quota or stores exist, so its output on a machine without Antigravity keeps exactly the Claude and Codex legs ([`report`](commands/report.md#antigravity)). An absent Antigravity leg renders the line "No Antigravity data found (no Antigravity store on this machine)." and adds nothing to combined values; a present one joins combined USD and tokens with its own completeness (`costComplete`, `totalTokensComplete`). Antigravity uses calendar weeks like Codex, refuses `--speed` and `--mode` on a direct request, and keeps `range-cost --total-only` refused whenever its leg is not absent. Its product contract is [`antigravity-parity.md`](antigravity-parity.md).

Codex project identity is root-qualified internally but exposes only an opaque
`projectKey` and privacy-safe label. An exact opaque key wins; an exact label
must be unique in the selected Codex set; ambiguous labels are usage errors.
Missing Codex project metadata degrades EXPLICITLY and never basename-merges: a
row whose root cannot be resolved is reported as unattributed rather than being
folded into another project that happens to share its directory basename, so a
`--source codex` or `--source all` total never silently absorbs one project's
spend into another's.
Codex cached input is token reuse, never a Claude cache hit. Its input is
inclusive of cached input and output is inclusive of reasoning output.

Direct source JSON carries source/status/data/warnings (`schema_version` stays
frozen for diff). Status is `ok`, `empty`, `partial`, or `unavailable`; a
source block in `all` is never omitted. Physical USD/tokens may be combined for
project/diff/range/cache output, but report has no combined field because
logical-limit series can overlap the same physical accounting rows.

The S3 acceptance rows `source-derived-project-attribution`,
`source-aware-cli-share-identity`, `report-per-source-never-blended`, and
`codex-token-reuse-forensics` are supported. `codex-cache-hit-rate-not-applicable`
remains deliberately not applicable. S4's dashboard backend contract and S5's
`source-aware-dashboard-share-identity` acceptance row are supported; S6 ships
the Codex conversation normalization/assembly kernel layer and S7 exposes it
through the conversation routes, transcript CLI, export/anonymization, payload
readback, and live-tail. S8 ships the native React UI and qualified reading
position, and S9 certifies the combined contract.

## Capability states

- `supported` means the provider exposes the semantics and cctally ships the
  outcome at this revision.
- `derived` means cctally truthfully derives the named equivalent from native
  provider data.
- `unavailable` means the required stable provider integration does not exist.
- `deferred` means the outcome is planned for its owner session, not shipped.
- `not applicable` means a provider-specific outcome has no meaningful
  counterpart.

Every capability below identifies its Claude and Codex state, owner session,
and the semantic boundary that applies. The matrix complements the executable
[manifest](../tests/fixtures/codex-parity/v1/manifest.json) and
[acceptance matrix](../tests/fixtures/codex-parity/v1/acceptance-matrix.json).

## Existing Codex support to preserve

Codex accounting ingest already powers `codex-daily`, `codex-monthly`,
`codex-weekly`, and `codex-session`, including their subgroup aliases,
source-native token accounting, embedded pricing, speed-tier pricing, budget
calculation, and `cache-sync --source codex`. These shipped outcomes are
`supported`; S1 must retain their terminal and JSON bytes while adding only
source-derived fields. The deliberate duplicate `token_count` dedup behavior
also remains supported. Since #1267 the calendar weeks of `codex-weekly` are
behind `--calendar-weeks`; its default is the 7-day quota week.

## S1 physical ingest foundation

S1 now parses each complete Codex rollout record once in binary mode and
retains the existing accounting row together with its complete canonical
physical event, source-derived thread facts, and native quota observations in
the local protected cache. This is a storage foundation, not a dashboard panel
or native conversation reader. S2 interprets the retained observations through
the native `cctally codex quota` commands and setup-managed lifecycle hooks;
S4 still owns dashboard reconciliation, S6 now owns normalization and assembly,
and S7–S8 still own routes, search, export, sharing, and browser storage.

The cache migration `024_codex_fused_ingest_rebuild` schedules a full replay of the local rollouts so the next Codex sync can rederive provider-root and thread facts without fabricating them from an older accounting-only cache. The migration itself keeps the cached Codex history; the sync replaces it only after confirming the rollouts can be read. On a Python without a zstd decoder, compressed rollouts cannot be read, so the cached history is kept and reported until a decoder is available (Python 3.14+ or `backports.zstd`), when the replay runs. Migrations `026_codex_conversation_key_backfill` and `027_codex_fork_preamble_rebuild` schedule the same replay.

## S6 conversation normalization

This section describes the work of that session. Since #945 the text is no longer stored: the index of the Codex transcripts holds the place of each event, and the reader applies the same normalization to the rollout file when it is asked ([The transcript store](architecture.md#the-transcript-store)).

S6 makes S1's write-only physical corpus readable. Inside the same per-file
`sync_codex_cache` transaction, a pure normalization kernel maps each buffered
`codex_conversation_events` batch to normalized message rows, file touches, and
browse rollups, replayable from the stored events by cache migration
`025_codex_conversation_normalization`; the normalized corpus gets its own
external-content FTS index with an independent lifecycle, and an explicit
`normalization_pending` capability state covers every store whose normalized
corpus is not yet authoritative — events predating that migration, or a
byte-zero replay still pending. Provider-neutral assembly kernels then derive the
first-meaningful-prompt title, digest-exact mirror pairing, canonical rendered
items with a qualified stable `item_key`, per-turn cost attribution
reconciling to a priced conversation total under an explicit
`effective_speed`, thread nesting from
`thread_source`/parent metadata, outline, browse/facets, and FTS5/LIKE search.
A thin provider-neutral dispatch routes a bare Claude session id to the
untouched Claude kernels and an opaque `IdentityV1` conversation key by source,
mapping both into one neutral envelope family with a source-tagged token union.
This is a kernel layer with zero user-visible surface: S7 wires the routes,
transcript CLI, export/anonymization, and live-tail, and S8 ships the React UI
and reading position. The Claude conversation kernels stay byte-untouched.

## S7 conversation routes, transcript CLI, and live-tail

S7 exposes the S6 kernel layer without changing the Claude surface. The twelve
conversation routes qualify in place: an entity id beginning `v1.` opts into the
neutral dispatch (`ok` → 200 JSON, `normalization_pending` → 200 JSON, `not_found`
→ 404 JSON, payload `gone` → 410, export `ok` → 200 `text/markdown`, Codex media →
404 `capability_unsupported`), and the three collection routes accept a strict
`?source={claude,codex}` with a per-route parameter whitelist; absent
qualification runs the legacy path byte-identically. The transcript CLI takes the
dual-form export positional (Codex conversations use the `v1.` key), a Codex-only
`--speed` (rejected on any non-Codex ref by resolved source), and a `--source`
search flag whose Codex output is a `Key/When/Project/Kinds/Snippet` table and a
stamped-first camelCase JSON envelope paginated by an opaque base64url cursor.
Qualified anonymization draws from the authoritative Codex tables via
`build_anon_plan_for_sources`, leaving the legacy plan and every bare-Claude byte
untouched. Targeted Codex ingest (`only_paths` + `targeted_clean`) and the
qualified live-tail SSE add new child threads mid-watch through a budgeted
directory frontier. Codex media stays capability-gated until real renderable
media is shown to exist. The React UI, reading position, and cross-source
combined presentation are delivered by S8.

## S8 qualified conversation workspace

S8 gives Conversations its own `Claude | Codex | All` rail control over the
persisted source selection. Claude and Codex browse and read through the same
qualified client contract. `All` issues one strict collection request
per provider and deterministically merges the results in the browser; it never
asks the backend for `source=all`, never deduplicates distinct qualified keys,
and source-labels every row. Because filters and sort are provider-local, the
combined rail disables them and says so instead of implying a cross-provider
server query.

The shared reader preserves each provider's native blocks and token meanings,
including Codex reasoning, cached input, tool events, thread links, payload
readback, find, export, and live-tail. Qualified Claude references take the same
neutral-envelope path, so permalinks, outline/find/prompt pagination, bookmarks,
and reading positions key by the opaque `(source, v1 key)` identity. Colliding
native UUIDs across providers or Codex roots therefore cannot share browser
state or routes.

The reader also maps validated Codex Card v1 plans, web searches, MCP
completions, and orchestration operations into shared native cards without
renaming provider facts. The cards retain ordered plan state, safe result links,
MCP server/tool/duration/error identity, agent operation state, and raw-payload
access. Child navigation is derived only from the server-issued opaque
`child_conversation` proof; ambiguous or absent proof cannot create a link.
Local/placeholder Markdown image targets are explicitly unavailable and make
no request, while normal provider-addressed media capabilities remain unchanged.

Qualified items keep the normalization kernel's semantic roles at the React
boundary: reasoning and tool calls remain assistant activity, standalone tool
outputs remain results, and injected context, skills, and lifecycle events keep
their provider labels. The detail reader retains every item, while its outline
is intentionally navigational—real prompts, logical assistant responses, and
compactions only. A leading Codex skill-link prompt is displayed as the skill
name plus prompt text without exposing the local `SKILL.md` target.

Comparison labels both runs by source. Cost and prompt count remain directly
comparable; tokens, errors, and files are displayed side by side as
provider-specific rather than assigned a false delta, and duration is marked
unavailable across providers. Copying a mixed comparison fetches each complete
export independently and concatenates two source-labelled sections, never a
blended transcript.

## Capability matrix

### Accounting

| Outcome | Claude | Codex | Owner | Truthful contract |
| --- | --- | --- | --- | --- |
| accounting ingest | supported | supported | S1 | Preserve existing Codex accounting while retaining source-qualified metadata. |
| daily, monthly, calendar-weekly, session | supported | supported | S1 | Keep the four Codex reports and aliases byte-compatible. |
| speed-tier pricing | supported | supported | S1 | Price each source under its native model semantics. |
| budget calculation and actual/projected alerts | supported | supported | S1 | Existing Codex budget semantics remain separately addressable; autonomous pure-Codex triggering is deferred to S2. |
| pricing coverage and drift | supported | supported | S1 | Existing Codex coverage/drift semantics remain supported. |
| cache sync | supported | supported | S1 | Source selection remains explicit. |

### Quota and provider analytics

| Outcome | Claude | Codex | Owner | Truthful contract |
| --- | --- | --- | --- | --- |
| physical rollout and quota retention | supported | supported | S1 | Retain complete local records and native quota observations only; interpretation remains S2 work. |
| quota history | supported | supported | S2 | `codex quota history` selects S1-retained local observations with their observed slot and actual duration. |
| statusline | supported | supported | S2 | `codex quota statusline` renders provider-native windows; it never fakes a Claude window. |
| forecast | supported | supported | S2 | `codex quota forecast` fits each provider-native reset window independently. |
| blocks | supported | supported | S2 | `codex quota blocks` preserves native reset windows; it does not translate `primary` or `secondary` to a fixed duration. |
| thresholds and alerts | supported | supported | S2 | Opt-in alerts are source-root and logical-limit qualified, with one terminal lifecycle per threshold/reset. |
| `report` and `$ / 1%` | supported | supported | S3 | Consume S2 quota kernels but compute per source and quota limit. |
| `percent-breakdown` / native quota breakdown | supported | supported | S2 | `codex quota breakdown` keeps milestone and query-time cost correlation per source root and logical limit. |
| `five-hour-breakdown` / native quota breakdown | supported | supported | S2 | Claude uses its five-hour breakdown; Codex uses `codex quota breakdown` over the selected native window rather than relabeling an arbitrary slot. |

### Analytics, sharing, and composition

| Outcome | Claude | Codex | Owner | Truthful contract |
| --- | --- | --- | --- | --- |
| project attribution | supported | supported | S3 | Group only after provider-qualified identity. |
| `diff` | supported | supported | S3 | Compare compatible, source-qualified measures. |
| `range-cost` | supported | supported | S3 | USD is source-native before optional combination. |
| `cache-report` cache hit rate | supported | not applicable | S3 | Codex has no Claude cache hit/miss/create/read analogue. |
| Codex token-reuse forensics | not applicable | supported | S3 | Shipped on the CLI: `build_codex_reuse_result` publishes `cachedInputPercent` / `cachedInputTokens` under a "Cached Input" column with the share title "Token Reuse Report". `cached_input_tokens` is a truthful provider-native outcome, never a hit rate. |
| share formats | supported | supported | S3 | Share artifacts retain source-qualified identity. |
| JSON/config behavior | supported | supported | S3 | New JSON fields are additive and use `schemaVersion` conventions. |
| source-aware composition | supported | supported | S3 | All-source views retain source labels and native detail. |

### Cache Report vocabulary

Normative. This subsection is what the CLI, the dashboard wire, and the dashboard UI must all conform to; the two rows immediately above must be read with it.

| Concept | Claude | Codex | Antigravity |
|---|---|---|---|
| Percent | cache hit rate — `cache_hit_percent` | cached input — `cached_input_percent`, labelled "Cached input" | cache read share — `cacheReadPercent` = cache read ÷ (input + cache read) over verified calls, labelled "Cache read share" |
| Saved | cache savings | reuse savings — a real measurement, kept | cache read savings — `cacheReadSavingsUsd` at the card's input minus cache-read rate, with its own priced-call count, labelled "Cache read savings" |
| Wasted | cache-write premium not recovered | not applicable — OpenAI charges no cache-write premium | not applicable — the cache-write duration is not recorded (`cacheWritePremiumUsd`) |
| Net | saved − wasted | not applicable as a distinct concept; definitionally equals saved | not applicable (`netCacheUsd`) |
| Efficiency | saved ÷ (saved + \|wasted\|) | not applicable | not applicable (`cacheEfficiency`) |
| Predicates | `{net_negative, cache_drop}` | `{cache_drop}`, worded "reuse drop" in user copy | not applicable (`cachePredicates`) |

**Antigravity (#1144 S1).** `cache-report --source antigravity` routes to `build_antigravity_cache_report_result` in `bin/_lib_source_analytics.py`. It reports `cacheReadPercent`, `cacheReadSavingsUsd`, `cacheReadTokens` and `cacheCreationTokens` (labelled "Cache create", with the absent, measured-zero and measured states) over verified calls only, and lists Claude's hit-rate, write-premium, net, efficiency and predicate fields and Codex's `cachedInputPercent` / `cachedInputTokens` under `notApplicable`. An All request for `--sort reuse` or `--only token-reuse` keeps selecting the Codex section.

**The names are not invented here, and the CLI is the reference implementation.** `cache-report --source codex` does not route through `bin/_cctally_cache_report.py` at all — it routes to `build_codex_reuse_result` in `bin/_lib_source_analytics.py`, which already renders a "Cached Input" column, publishes `cachedInputPercent` / `cachedInputTokens`, and titles its share artifact "Token Reuse Report". That kernel contains no anomaly concept whatsoever. This subsection documents what the CLI does and requires the dashboard wire and UI to match it; the CLI itself is unmodified by #443 S2.

**Not applicable is not unevaluated.** "Unevaluated" means the predicate or figure could be computed given more data — a thin baseline resolves with time. "Not applicable" means the concept does not exist for that provider and never will. `net_negative` is not a Codex predicate that failed to run; it is not a Codex predicate. Codex `wasted_usd` is not unknown; it is structurally absent. This is what keeps the Codex Flag column from reading `partial` in perpetuity.

**One threshold.** `anomaly_threshold_pp` stays a single global setting and governs the reuse-drop predicate on Codex exactly as it governs `cache_drop` on Claude. No per-provider threshold exists.

**The transition is retired atomically (#465).** The Codex wire publishes only the authoritative `cached_input_percent`; `wasted_usd` and `fourteen_day_efficiency_ratio` are `null`, with `not_applicable` carrying the user-facing reason; and `SOURCE_SCHEMA_VERSION` was 4 at the time of that change (it is 8 as of #556 S5; the authoritative ledger is `docs/dashboard-gotchas.md`). The source-aware client accessor reads only `cache_hit_percent` for Claude and only `cached_input_percent` for Codex, so neither provider silently borrows the other's field.

### Dashboard

| Outcome | Claude | Codex | Owner | Truthful contract |
| --- | --- | --- | --- | --- |
| source-aware envelope and hero | supported | supported | S4/S5 | `/api/data` adds immutable Claude, Codex, and presentation-only `all` states without changing the legacy Claude subtree; Claude and Codex feed the same canonical hero composition from their own cycle data. |
| periods, sessions, projects, qualified details | supported | supported | S4 | Source-qualified routes own their opaque keys; same labels or native IDs never fall back across providers. |
| quota blocks and alerts | supported | supported | S4 | Native quota windows and provider-specific alerts stay side by side, never merged. |
| share backend | supported | supported | S4 | Render, compose, presets, and history carry `source`; `all` renders labelled provider sections rather than a blended quota. |
| visible source selector and sharing controls | supported | supported | S5 | The Header radiogroup selector (`v` to cycle) drives every panel, modal, alert filter, and share default; capability gating hides ghost panels, and the source picker/matrix stamps every render, compose, preset, and history request with an explicit source. |
| source-aware dashboard share identity | supported | supported | S5 | Basket items, composer sections, presets, and history rows carry and display their captured source; a mid-flow selector switch never restamps an open share flow; `all` composes provider-labelled sections and never a blended snapshot. |
| dashboard cache-report / token-reuse forensics panel | supported | supported | S5 | Claude and Codex use the canonical Cache Report composition; Codex fills it from its provider-owned computed cache/accounting data instead of displacing the canonical hero metrics with token counters. |
| debug diagnostics | supported | supported | S4 | Loopback-only `/api/debug/backend` reports source-aware aggregate counts and opaque versions. |

## S4 dashboard backend contract

`GET /api/data` now appends `source_schema_version`, `default_source`,
`source_order`, and `sources` to the existing Claude-compatible envelope. The
published states are `claude`, `codex`, and presentation-only `all`; an
unavailable source fails closed rather than triggering request-time ingest.

`GET /api/source/<source>/<resource>/<opaque-key>` serves a published
`session`, `project`, or `block` only for its physical `claude` or `codex`
owner. Codex details re-query the bounded relational cache with `sync=False`
and reuse the native session, project, quota, milestone, and forecast kernels;
they do not walk rollout files or fall back to published summary rows. `all`,
malformed pairs, and unavailable domains return the generic
`source_capability_unavailable` error; an unknown valid key returns generic
`source_resource_not_found`. Neither response includes roots, paths, native
keys, logical limits, or exception text.

The dashboard share backend accepts an optional `source` of `claude`, `codex`,
or `all` on render, composer recipes, presets, and history. Omitted source
keeps the legacy Claude request/response shape. Source-aware `all` output is
two labelled provider sections, never a fabricated combined quota. The browser
source picker is intentionally deferred to S5. Explicit Codex reports pass
through the canonical Codex share kernel, use the configured calendar-week
boundary for current-week output, and derive drift digests from Codex state.

### Conversations

| Outcome | Claude | Codex | Owner | Truthful contract |
| --- | --- | --- | --- | --- |
| browse, search, and facets routes | supported | supported | S8 | The dual-form `v1.` entity routes and strict `?source=` collection routes expose normalized conversations with opaque qualified keys; the React rail consumes them for Claude, Codex, and locally composed All. |
| title and outline | supported | supported | S6 | First meaningful user prompt is the initial Codex title fallback; the normalization/assembly kernels derive the title and outline. |
| tools, reasoning, events | supported | supported | S6 | Preserve observed provider record distinctions in the normalized message rows and neutral detail blocks. |
| thread nesting | supported | supported | S6 | Use `thread_source`/parent metadata, never an `agent-` filename convention. |
| find | supported | supported | S7 | In-conversation find anchors both providers with one `item_key` contract and honest FTS/LIKE selection. |
| comparison and navigation UI | supported | supported | S8 | Both runs retain source labels and opaque qualified identities; mixed-provider metrics are compared only where semantics are compatible. |
| reading position | supported | supported | S8 | `readingPosition.ts` stores source plus opaque qualified key, keeping native-key collisions isolated. |
| transcript CLI and anonymized/raw export | supported | supported | S7 | Qualified export anonymizes via `build_anon_plan_for_sources`, while `build_anon_plan_for_db` and every bare-Claude call site stay byte-frozen; CLI export byte-matches the HTTP export in both modes. |
| payload readback and live-tail | supported | supported | S7 / #331 A-B | The `block_key` selector supports Codex call/output/event payloads (including full structured patch cards); the dashboard consumes validated Card v1 terminal/patch detail while retaining raw payload access and generic future-wrapper fallback. Qualified live-tail SSE uses budgeted directory-frontier child discovery; affected capabilities degrade independently. |
| media readback | supported | unavailable | S7 | Codex media returns an explicit `capability_unsupported` response until real renderable media is shown to exist in rollouts. |

### Lifecycle and governance

| Outcome | Claude | Codex | Owner | Truthful contract |
| --- | --- | --- | --- | --- |
| setup-managed autonomous sync and alerts | supported | supported | S2 | Native Codex `Stop`/`SubagentStop` hooks run a local all-root sync, reporting reconciliation, and due-root-only alert evaluation without provider crossover. |
| doctor, setup, and uninstall | supported | supported | S2 | Report source-specific local freshness, hook configuration, and lifecycle activity; uninstall removes only cctally-owned handlers. |
| `refresh-usage` / provider-live OAuth refresh | supported | unavailable | S2 | Codex has no provider-live/OAuth analogue. |
| local rollout quota freshness/reread | supported | supported | S2 | S2 surfaces freshness of locally retained rollout captures only; it is not a provider-live refresh. |
| record-credit/reset reanchoring | supported | not applicable | S3 | Claude Code credit/reset semantics are provider-specific. |
| Claude Code hooks | supported | not applicable | S3 | No fake Codex hook counterpart is introduced. |
| TUI presentation | supported | not applicable | S9 | TUI stays under the approved bugfix-only freeze. |

## Provider-qualified identity

Every new cross-source resource uses `IdentityV1`: version, source,
resource kind, non-reversible source-root fingerprint, native key, and parent
key. Its public form is an opaque, versioned URL-safe encoding; consumers
compare or round-trip it and do not split it. Absolute roots never enter URLs,
browser storage, share artifacts, or public fixture expectations.

The corpus deliberately makes one Claude session and one Codex thread share a
UUID, and makes two Codex roots share the same inner UUID. Their qualified
identities differ. It also supplies a parent/child relationship through
`thread_source`, proving that provider metadata rather than a filename names
Codex nesting.

## Generic quota and schema tolerance

A quota observation records source, capture time, observed slot, optional limit
ID/name, positive `windowMinutes`, percent, reset time, and optional provider
metadata. Its stable logical per-window key is the root-qualified composite
`{source, sourceRootKey, limitId, observedSlot, windowMinutes}`. `limitId` is
an input, not a globally unique winner: the provider root, observed slot, and
actual duration keep colliding envelopes distinct. `primary` and `secondary`
remain observed labels, never global aliases for 5h or 7d.

The fixture snapshot is version-tolerant feature detection, not a closed JSON
schema. Binary parsing preserves physical byte offsets; unknown records/fields
are retained or ignored without aborting accounting. Missing `rate_limits`, a
malformed individual window, a partial final line, and legacy envelopes degrade
quota only when safe accounting or metadata remains. The synthetic corpus
includes each case and no live rollout content.

## Combined arithmetic

| Measure | Across sources | Rule |
| --- | --- | --- |
| USD cost | additive | Sum values computed under each provider's pricing semantics. |
| Input/output/total tokens | additive only with source-native labels retained | A combined total may be shown, but detail must not relabel cached input or reasoning as Claude cache-create/cache-read. |
| Quota used percent | never additive or averaged | Render independent source/limit windows side by side. |
| Quota reset/window | never merged | Keep the source, limit identity, duration, and reset together. |
| `$ / 1%` | never additive or averaged | Compute and display per source and per logical limit only. |
| Percent milestones/marginal cost | never merged | Keep per source and quota limit. |
| Budget | additive only for an explicitly combined USD budget | Provider budgets and alerts remain separately addressable. |
| Projects/sessions | aggregate only after qualified grouping | Same labels or UUIDs do not imply shared identity. |

In short: never sum or average quota percentages, reset/window values,
`$ / 1%`, or percent milestones.

## Explicit exceptions and delivery order

Codex local-rollout reread is not a live OAuth pull. Codex token reuse is not
Claude cache hit/miss/create/read reporting. The first meaningful user prompt
is a fallback title, not an assumed provider AI title. There is no fake Codex
record-credit/reset reanchoring or Claude Code hooks. The TUI freeze remains
explicit.

The completed delivery graph is `S0 → S1`; `S1 → S2, S3, S4, S6`; `S4 → S5`;
and `S6 → S7 → S8`, with S2/S3/S5/S8 feeding S9. #293 S4 preceded S5. The
phase boundaries allowed S6–S8 to defer independently during delivery; final
S9 certification promotes the shipped rows only after their executable and
real-product evidence passes. TUI stays under the approved bugfix-only freeze
and remains explicitly not applicable to cross-provider parity.

## Evidence

The approved [S0 design](superpowers/specs/2026-07-14-294-s0-parity-contract-design.md),
generated [manifest](../tests/fixtures/codex-parity/v1/manifest.json), generated
[acceptance matrix](../tests/fixtures/codex-parity/v1/acceptance-matrix.json),
and issue #294 define this contract. The executable guards are in
`tests/test_codex_parity_contract.py`.
