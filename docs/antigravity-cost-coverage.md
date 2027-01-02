# Antigravity cost coverage

cctally's Antigravity numbers come from the conversation stores that the official Antigravity clients (the App, the interactive CLI and the standalone IDE) keep on this machine. This page says what those numbers count, what they cannot count, and what their dollar figure means.

**Antigravity totals count only calls retained locally (a lower bound). Cost is a dated API-equivalent list price, not a subscription charge.**

## What is counted

The unit is a model **attempt**: one call the client made to a model, so a single message you send can account for several. Every locally retained, identifiable attempt in a recognized store is counted exactly once.

- **Retries and child conversations** count as their own attempts.
- **Copies count once.** The same call seen in a backup copy, a moved store, a second root or an IDE store shared with the App counts once.
- **Retained after deletion.** Once counted, a call stays in `cache.db` after Antigravity deletes or moves its store. Those calls exist nowhere else, so `cache.db` is re-derivable from source files except for Antigravity calls whose source Antigravity has deleted, and `cache-sync` never prunes Antigravity history.
- **Read-safe.** Each store and its write-ahead log are copied by an isolated child process and decoded from the copy. Committed calls that are still only in the write-ahead log are counted.

## What is not counted

These are reported as coverage, never estimated:

- calls the client does not retain locally: hidden safety calls, title generation, autocomplete, and remote conversations with no local usage;
- compaction steps for which Antigravity stores no usage. When it compacts a long conversation it does not always keep the call's tokens, and such a step leaves nothing to count;
- stores in an unsupported format, or that could not be read (permission or I/O error);
- stores that changed while being read or were not reached, whose last accepted totals are shown;
- records missing the identity or time needed to count them;
- calls lost with an earlier `cache.db` (a lost-history footnote names the date).

The first two cases leave no trace of a call, so only the lower-bound line covers them. Each other case adds a footer line to the report and sets `costComplete` or `totalTokensComplete` to `false` in JSON. A report never presents a partial population as complete or as zero.

## Token lanes

Antigravity records input (uncached, exclusive of cache read), output (thinking plus visible text), cache write, cache read, thinking and visible output. Reports show input, output, cache create and cache read; JSON carries all six lanes and how many calls presented each one.

- A lane that no call presents shows `—`, as cache write does today. A measured zero shows `0`.
- Revision-1 stores omit zero counters, so for a verified call an absent counter contributes 0 to Total Tokens and Cost while its cell still shows `—`.
- **Total Tokens** is input + output + cache write + cache read over verified calls. Thinking is part of output and is never added on top.

### Verified token relation

A call's lanes are only summed and priced when its token relation is verified: its model is on cctally's verified list, its usage came from a recognized revision-1 store layout, and none of its priced lanes conflicts between copies. The list is `gemini-helium`, `gemini-4-helium`, `gemini-helium-tiered`, `gemini-4-hydrogen`, `gemini-4-hydrogen-tiered`, `gemini-4-neon`, `gemini-4-carbon`, `gemini-4-argon`, `gemini-3.6-flash`, `gemini-3.7-flash`, `gemini-3.8-flash` and `gemini-3.1-pro-preview`.

Native evidence that input excludes cache read and output includes thinking exists for Gemini 4 Neon, Gemini 4 Hydrogen (including `gemini-4-hydrogen-tiered-high`) and Gemini Helium (`gemini-4-helium` and `gemini-helium-tiered-xhigh`). Extending the same relation to the other listed models is a recorded assumption. Third-party models (`claude-*`, `gpt-oss*`), unlisted models and calls with no model are unverified: they keep their raw lanes but are excluded from Total Tokens and Cost.

## Cost

Cost applies Google's published Gemini API list price for the paid Standard tier at the time of each call. It is what the same tokens would cost through the API, not what an Antigravity subscription charges, and no surface presents it as a subscription charge. JSON carries `priceBasis: "api-equivalent-list-price"` and `pricingSnapshotDate`.

- **Dated cards.** Each model has immutable, time-bounded rate cards in USD per 1M tokens for input, output and cache read. A call is priced with the card in effect at its own timestamp, and output is charged once, including thinking.
- **Redirects.** A model that Google retired onto another model is priced as its target at the same instant, and still displayed under its own name.
- **Whole-request tier.** A card with a context tier prices every lane at the tier rates when input + cache read exceeds the threshold.
- **No assumed time zone.** A price change announced only as a calendar date leaves a window of about a day in which a call's price cannot be decided; calls inside it are unpriced as "no dated price".
- **Staleness.** Open-ended cards stop pricing 45 days after the pricing snapshot date. Later calls are unpriced and `cctally pricing-check` flags them.

An unpriced call is excluded from Cost and named in the footnote "* N calls (models) could not be priced (reasons) and are excluded from Cost.", with one of these reasons:

| Reason | Meaning |
| --- | --- |
| unknown model | The model has no price card. |
| no dated price | No card covers the call's time, or the time falls in an undecided window. |
| unresolved model | The call has no model name (see below). |
| third-party model | A `claude-*` or `gpt-oss*` model, whose token relation is not verified. |
| unverified token relation | The model or store layout is not verified (see above). |
| incomplete usage | A priced lane conflicts between copies, or the usage vector is incompatible. |
| cache-write price unavailable | The call wrote cache tokens and the card has no cache-write price. |

`costUSD` is the exact sum over priced calls, and `null` when none is priced.

### Calls without a model name

When Antigravity compacts a long conversation, it can store that call with a model number and no name. cctally then takes the name from the conversation itself: the ordinary calls of the same conversation carry both the number and the name. The call gets the name only when one of those calls names the number and no record of the conversation gives it another name. Otherwise it stays an "unresolved model", for example when no call names the number, when two names differ, or when its own records disagree about the model. cctally never guesses a name from another conversation or from a fixed list. This also applies to calls that an earlier version stored: one whose conversation names the number takes that name after the update and is then priced like any other call, and one whose conversation does not stays unresolved. If you move the Antigravity folder and later bring it back to the old place, cctally starts a new history there, and that history gives no name to a compaction call of a conversation that the old history also has.

## Checking the price table

`cctally pricing-check` scans every retained Antigravity call through the same pricing path the reports use. Its JSON always carries an `antigravity` leg; the terminal shows an Antigravity section only when there is a finding, labelled "unpriced (excluded from Cost)", with the remediation "review ANTIGRAVITY_MODEL_PRICING; bump ANTIGRAVITY_PRICING_SNAPSHOT_DATE on sync."

## See also

- [`antigravity`](commands/antigravity.md), the Antigravity report subgroup
- [Claude cost coverage](claude-cost-coverage.md)
- [`pricing-check`](commands/pricing-check.md)
