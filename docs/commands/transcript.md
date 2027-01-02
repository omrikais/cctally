# `transcript`

Export or search your conversation transcripts. `transcript export` produces an **anonymized-by-default** Markdown copy of a whole session — the same scrub the dashboard's Export ▾ menu applies — so the natural "share this session" action is safe by default. `transcript search` is a scriptable front end to the dashboard's cross-session search.

Both subcommands find the conversation in the [transcript index](../runtime-data.md#transcript-files), which the dashboard and `cctally cache-sync` keep up to date, and read its text from the original transcript files. Costs come from `cache.db`. The commands do not look for new messages, so the output reflects the last sync.

While the transcripts are read for the first time, after an installation or an update, the commands answer from what is read so far and say how much that is on stderr; each call also reads a little further. When nothing is read yet they say so and name `cctally cache-sync`.

A conversation whose transcript file was deleted or cannot be read has no text to export: `export` prints `transcript: the conversation for … cannot be read:` with the reason and exits `1`. When only some of its files cannot be read, the export begins with a line that says how many are missing and why. [`conversation.archive`](config.md) keeps a copy, so that this does not happen.

Both sources are addressable. `export` takes either a Claude `sessionId` **or** an opaque `v1.` conversation key (Codex conversations are only addressable by their `v1.` key); `search` picks the provider with `--source {claude,codex}` (default `claude`). Absent qualification, the Claude behavior is byte-identical to before.

> **Claude cost coverage:** Claude conversation cost metadata and search cost
> filters are [transcript-derived lower
> bounds](../claude-cost-coverage.md), not exact `/usage` billing totals.
> Codex accounting is unaffected.

The CLI exports one resolved conversation at a time. The dashboard's
mixed-source comparison copy action composes two such whole exports as separate
source-labelled Run A / Run B sections; it does not merge provider transcript
bodies or invent a combined CLI source.

## Synopsis

```
cctally transcript export <id> [--scope {all,prompts,chat,recipe}] [--raw]
                               [--speed {auto,standard,fast}] [--account REF]
                               [-o PATH]
cctally transcript search <query> [--source {claude,codex}]
                                  [--account REF]
                                  [--kind {all,prompts,assistant,tools,thinking,title,files}]
                                  [--limit N] [--offset N] [--cursor TOKEN]
                                  [--project LABEL ...] [--model FAMILY ...]
                                  [--date-from YYYY-MM-DD] [--date-to YYYY-MM-DD]
                                  [--cost-min USD] [--cost-max USD] [--rebuild-min N]
                                  [--json]
```

## `transcript export`

Renders one whole conversation to Markdown. The output is byte-for-byte the same as the dashboard's `GET /api/conversation/<id>/export` download — the CLI is a thin wrapper over the same renderer, for both providers and in both anonymize and raw modes.

In the export of a Codex conversation every message, prompt and reasoning text is whole, whatever its length. A tool call or tool output longer than 16,000 characters is cut there and ends with `… [truncated]`.

- `<id>` — a Claude `sessionId` **or** a `v1.` conversation key (positional, required). A `v1.` key routes through the provider-neutral dispatch; anything else is the legacy Claude path, byte-unchanged. A Codex conversation is only addressable by its `v1.` key.
- `--scope {all,prompts,chat,recipe}` — which slice to render (default `all`). The four scopes apply to Claude conversations; a **Codex** conversation supports only the default whole-conversation export, so any other `--scope` on a Codex `v1.` key is a usage error (exit 2).
  - `all` — full fidelity: prose, thinking, tool calls (Edit diffs, Bash commands + results), meta turns, and grouped subagent threads.
  - `prompts` — the main-thread human prompts only, each as `## Prompt N`.
  - `chat` — human + assistant prose only (no thinking, tools, or meta).
  - `recipe` — a `# Replay recipe` header plus a numbered list of the main-thread prompts.
- `--raw` — disable the whole scrub (identity **and** secrets). The result is byte-identical to the dashboard's raw export. Use this only for a transcript you intend to keep private. Qualified (`v1.`) exports anonymize by default via the provider-aware plan (which draws Codex roots and labels from the authoritative Codex tables); `--raw` escapes it.
- `--speed {auto,standard,fast}` — the Codex service tier used for per-turn cost in a Codex export (default `auto`, using the recorded tier for each request and Standard if unknown). Speed is Codex pricing behavior, so an **explicit** `--speed` (any value, including `auto`) on a bare Claude id or a `v1.` **Claude** key is a usage error (exit 2) — never a silent no-op. Omit it for Claude exports.
- `--account REF` — restrict every exported transcript leaf to one account, resolved by label, email, or immutable key prefix within the conversation's provider. The filter applies to the body, title provenance, files/media, tokens, and cost; omitting it preserves the merged export bytes. Attribution requires the cache and fails closed with exit `3` when unavailable.
- `-o`, `--output PATH` — write to `PATH` instead of stdout. The file receives the exact same bytes stdout would; nothing else is printed on stdout.

**Emission is byte-exact.** The export is written as raw UTF-8 with no added trailing newline (the render already ends in exactly one). This is what lets `transcript export` byte-match the dashboard endpoint — a qualified default export byte-matches `GET /api/conversation/<v1key>/export?anonymize=1`, and `--raw` byte-matches the un-parameterized download — and lets you diff two exports meaningfully.

**Codex conversations that wait for accounting.** A Codex conversation whose rollouts are not all accounted for yet cannot be exported. The command prints `transcript: Codex conversation is not yet normalized — retry shortly` to stderr and exits `1` — never a 0-exit empty export. The dashboard finishes that work in the background, and `cctally cache-sync --source codex` does it at once.

## `transcript search`

Cross-session search over your transcripts. It mirrors the dashboard's search + browse-filter surface. With a SQLite that has no FTS5 there is no search index: the search then reads the transcript files themselves, newest conversation first, matches the query as one piece of text (`mode: "like"`), and stops after a while. It then prints how far it got and `next: --cursor <token>`, which goes on from there.

**Search output is raw.** Search is a *navigation* surface — it helps you find the session to open — not a sharing artifact, so its output (snippets, project labels, session ids) is never anonymized. Anonymize at export time, not at search time.

- `<query>` — the search text (positional, required).
- `--source {claude,codex}` — which provider's conversations to search (default `claude`). The default-Claude table and `--json` envelope are byte-frozen; `--source codex` selects the Codex output described below.
- `--account REF` — restrict search, snippets, facets, and returned conversation keys to one account. Refs use the same provider-scoped label/email/key-prefix resolution as other account-aware commands; omitting the flag preserves the merged output bytes.
- `--kind {all,prompts,assistant,tools,thinking,title,files}` — the search facet (default `all`; identical taxonomy for both providers).
- `--limit N` — max results (default `50`).
- `--offset N` — Claude-only result offset (default `0`). Codex search paginates by opaque cursor, so `--offset` with `--source codex` is a usage error (exit 2).
- `--cursor TOKEN` — Codex pagination cursor, taken from a prior response's `nextCursor` (the JSON footer, or the `next: --cursor …` line in the table). With `--source claude` it only goes on with a search that stopped early; an unknown token is a usage error (exit 2) for both.
- `--project LABEL` / `--model FAMILY` / `--date-from` / `--date-to` / `--cost-min` / `--cost-max` / `--rebuild-min` — Claude-only filter axes. The Codex search kernel has no filter axes, so any of these combined with `--source codex` is a usage error (exit 2) rather than a silently-ignored filter. Date-only values are resolved in your `display.tz`, using the same parser the dashboard filter uses.
- `--json` — emit a machine-readable envelope instead of the table (see below). The default output is a content-sized table.

### Codex search output

`--source codex` renders its own table — `Key / When / Project / Kinds / Snippet` — where `Key` is the **full, untruncated** `v1.` conversation key (so `search` → `export` pipes directly), `When` is the hit conversation's last activity rendered in your `display.tz`, `Project` is the project label (`—` when unknown), and `Kinds` are the match badges. When more results exist, a trailing `next: --cursor <token>` line prints the pagination cursor.

Its `--json` is a source-qualified, stamped-first camelCase envelope (distinct from the frozen Claude shape):

```
{
  "schemaVersion": 1,
  "source": "codex",
  "query": "<query>",
  "mode": "fts" | "like",
  "total": <int>,
  "hits": [
    {
      "conversationKey": "v1.…",
      "itemKey": "…",
      "title": "…",
      "snippet": "…",
      "badges": ["tool", ...],
      "lastActivityUtc": "…Z",
      "projectLabel": "…"
    },
    ...
  ],
  "nextCursor": "<token>" | null
}
```

When nothing is read yet, the result is empty with a one-line stderr note and exit `0` — "nothing yet" is a truthful navigation answer, not an error. The additional keys described [below](#what-a-search-left-out) can appear here too.

### Claude search `--json` schema

`schemaVersion: 1`. The envelope is stamped first, then an explicit camelCase mapping of the search result:

```
{
  "schemaVersion": 1,
  "query": "<query>",
  "mode": "fts" | "like",
  "hits": [
    {
      "sessionId": "...",
      "uuid": "...",
      "projectLabel": "...",
      "title": "...",
      "ts": "...Z",
      "snippet": "...",
      "matchKinds": ["tool", ...],
      "costUsd": 0.0
    },
    ...
  ],
  "total": <int>,
  "kind": "<facet>",
  "searchDepth": "full"
}
```

`mode` and `searchDepth` are `null` when nothing is read yet. Consumers must tolerate unknown keys (additive evolution).

### What a search left out

Both envelopes add keys only when there is something to say:

- `indexing` — the share of the transcripts that is read so far, from `0` to `1`, while they are read for the first time.
- `incomplete` — how many conversations could not be searched in full because a transcript file is missing, unreadable or not read to its end.
- `partial` — `searchedToUtc` and `nextCursor`, when a search without FTS5 stopped before the oldest conversation.
- On a hit, `sourceState`, `sourceStateReason` and `incomplete` — why the text of this conversation cannot be read, or not all of it. Its `snippet` can then be `null`.

## What anonymized export covers — and what it does not

Anonymization is **best-effort over known tokens; review before sharing.** The tested guarantee is that zero *known* identity tokens survive an anonymized export of a fixture session — nothing broader is claimed.

**Covered (replaced with stable placeholders):**

- Observed project roots → `project-1`, `project-2`, … (numbered deterministically by path), including each root's dash-encoded directory variant (as it appears under `~/.claude/projects/<encoded>`).
- Project labels (basenames) → their root's `project-N`.
- Home directories → `~`; usernames (home-dir basenames) → `user`.
- A small documented set of high-precision secret patterns, redacted to `[REDACTED:<name>]`: Anthropic keys (`sk-ant-…`), generic `sk-…` keys, GitHub tokens (`ghp_`/`gho_`/`ghu_`/`ghs_`/`ghr_`/`github_pat_…`), AWS access keys (`AKIA…`), Slack tokens (`xox[baprs]-…`), `Bearer <token>` values, `Authorization:` header values, and assignments to a key such as `token`, `DB_PASSWORD` or `"api_key"` (the key and the separator are kept, the value redacted).

**Which assignments are hidden.** The key words are `api_key` (also `api-key` and `apikey`), `secret`, `secret_key`, `secret_access_key`, `token`, `password` and `passwd`, in capital or small letters. A value of 6 or more characters is hidden in these forms:

- a key word alone, with `=` or `:` behind it: `password = …`, `token: …`, and `\npassword: …` for a line break in JSON;
- a key word behind an underscore: `DB_PASSWORD = …`, `client_secret: …`;
- any word that ends in a key word, directly before `=` and without blanks: `PGPASSWORD=…`, `authToken=…`;
- any word that ends in a key word, before a value in quotes: `{"password": "…"}`, `'api_key': '…'`, `clientSecret: '…'`, `os.environ["DB_PASSWORD"] = "…"`, `SECRET_KEY = b"…"`, and `{\"password\": \"…\"}` for JSON inside a string;
- the same with a simple type between them and a blank before the `=`: `client_secret: string = "…"`, `DB_PASSWORD: str = "…"`. The type is hidden with the value. Behind a type with round brackets, `::`, quotes or a blank inside, the value can stay visible;
- the key `Authorization` in quotes: `{"Authorization": "Basic …"}`.

`:=` counts like `=`, except in the third form, and so does `=>` before a value in quotes: `db_password := …`, `'password' => '…'`.

These stay as they are:

- a plural or another ending: `max_tokens: 200000`, `TOKEN_ID=…`;
- a value of fewer than 6 characters: `DB_PASSWORD=abc`;
- a plain call, an index or a list behind a key of the second form, behind `secret_key` and `secret_access_key` alone, or behind a key after a line break in JSON: `next_token = parse(…)`, `auth_token: Optional[str]`. A password that reads like a call, as in `db_password: abc(def`, stays visible too. Directly before `=` only `$(…)` stays: `GITHUB_TOKEN=$(gh auth token)`. Behind one of the other key words alone nothing stays, so the call in `token = parse(…)` is hidden;
- a key in quotes with a value without quotes: `"page_token": page_token`;
- a key word glued to another word, when the value has no quotes and a blank or a colon stands between: `adminPassword: …`, `PGPASSWORD: …`;
- `{"Authorization": "Bearer …"}`, unless 16 or more letters, digits or signs of `._~+/=-` follow in a row. A token such as `1|…` stays visible.

Some ordinary text is hidden as well: a plain word behind a key (`refresh_token: string`), a call with more signs than a name (`auth_token = format!(…)`, `next_token = &tokens[0]`), a call whose name is the name of one of your projects, a text behind the arrow of `token => "…"`, a value of a quoted `Authorization` that is no secret (`"authorization": "required"`), and the text between a type with brackets and the next value in quotes (`auth_token: Optional[str], user = "…"`).

**A secret stays hidden whatever your projects are called.** With a project called `token`, the line `token: …` becomes `project-1: [REDACTED:secret-assignment]`: the word is replaced like every other project name, and the value is hidden all the same. This also holds for a value that contains a name, and for a letter such as `é` directly before the key word. A project called `REDACTED` does not change a marker. Anonymizing an export again keeps it as it is, unless a project is really called `user` or `project-1`.

**NOT covered (not comprehensively detected or guaranteed removed in v1):** emails, IP addresses, hostnames, remote URLs (e.g. git remotes), session ids, and any project identity that is not present in cctally's cache. A known identity substring may still be replaced *inside* one of these (e.g. a username inside an email), but the classes themselves carry no guarantee. Common-word project labels (a repo literally named `test`) will also replace that word in prose — identity beats readability in anonymized mode, and `--raw` is one flag away.

**Names inside longer words stay.** A bare project label or username is kept when it is only a part of a longer word, because such words are mostly file names and code identifiers. It stays when

- a letter, a digit or an underscore stands directly behind it: `name2`, `name_x`, and the last word of markdown `_emphasis_`;
- a full stop or a hyphen stands behind it and leads on to a letter or a digit, directly or after underscores: `name.py`, `name.github.io`, `name-other`, `name.__init__`;
- a letter, a digit, an underscore, a full stop or a hyphen stands directly before it: `my-name`, `.name`, `_name`.

A full stop or a hyphen that ends the name does not protect it: in `Ask name.`, `name...` and `name--then` the name is replaced. These limits apply only to bare names, not to the full paths, home directories, encoded dirnames and secret patterns listed above.

**Point-in-time numbering (not persisted).** The `project-N` numbers are derived fresh from the cache at export time and are not stored — the same project can map to a different number in a later export as your observed projects change. Do not treat `project-3` as a stable identifier across exports.

## Exit codes

- `0` — success (including a search with zero hits, and a search while nothing is read yet).
- `1` — unknown conversation on `transcript export` (either source), a conversation whose transcript files cannot be read, a Codex export that waits for accounting, or a read that took too long (a `transcript: …` message is printed to stderr).
- `2` — usage / validation error: a bad flag, an unknown `--scope`/`--kind`, a malformed `--date-from`/`--date-to`, an explicit `--speed` on a non-Codex ref, a non-default `--scope` on a Codex export, an unknown `--cursor`, or `--offset` or a filter flag with `--source codex`.
- `3` — `--account` was requested but the attribution cache is unavailable, or the anonymized export cannot be produced: because a Codex project path cannot be read or safely attributed to the selected account, or because not every transcript is read yet, so a name could be missing from the list of names to replace. Also when the transcript index cannot be used now: `transcript: the transcript index cannot be used now: …` says why, for example that it belongs to a newer cctally or that `cache.db` is damaged.

See [`docs/cli-contract.md`](../cli-contract.md) for the repo-wide exit-code taxonomy and JSON envelope conventions.

### The anonymized export fails closed on an unreadable Codex project path (#850)

Codex stores a conversation's working directory as `codex_conversation_threads.cwd`, and a value whose bytes are not valid UTF-8 cannot be decoded into a scrub token. While any Codex thread's `cwd` is undecodable, every anonymized export whose plan includes the Codex leg refuses rather than emitting bytes that only look scrubbed, because a path the store cannot supply as a token can appear in any transcript, not only in the conversation that owns the bad row. The command prints

```
transcript: anonymized export is unavailable: N Codex project path(s) could not be read; run cctally cache-sync --source codex --rebuild
```

to stderr, writes nothing, and exits 3. The rebuild is a real remedy: `cache-sync --source codex --rebuild` clears the derived Codex rows and re-derives every `cwd` from the rollout JSON as a Python string or NULL.

`--raw` escapes the refusal, `transcript search` is unaffected, and an anonymized export of a Claude conversation is unaffected, because its plan carries no Codex leg. The count is read over the raw threads table, so an `--account`-scoped export refuses on the same condition an unscoped one does.

### Account-scoped Codex project paths

An account-scoped export uses Codex project paths only when the stored physical records establish that they belong to the selected account. A conversation may switch accounts within one rollout file, so its thread-level working directory alone does not establish that ownership. If the path needed to anonymize a scoped copy cannot be safely attributed, the command exits 3 without writing a partial export. The dashboard's anonymized export and per-item Anon copy refuse on the same condition; the browser's `anon-map` never receives an unproven path token. Raw export remains available when you need to inspect the original transcript privately.

For ambiguous ownership the CLI reports the number of affected path rows and suggests `--raw` or omitting `--account`. The two dashboard routes answer HTTP 409 with `status: "anonymization_unavailable"`, `reason: "ambiguous_account_provenance"`, and no Markdown or token map. A store read error also aborts the copy instead of returning an incomplete plan.

## Implementation

The anonymization plan is a pure kernel, `bin/_lib_conversation_anon.py`, so the CLI and the dashboard `/export` route produce byte-identical output from one implementation. A qualified reference resolves its plan through that kernel's `build_anon_plan_for_sources`, which is what lets one export mix Claude and Codex identifiers without either provider's tokens leaking into the other's scrub set. The command glue — argument parsing, source resolution and rendering — is `bin/_cctally_transcript.py`.
