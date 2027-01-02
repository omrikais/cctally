<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/img/logo-dark.png">
    <img src="docs/img/logo-light.png" alt="cctally" width="600">
  </picture>
</p>

<p align="center">
  <strong>Understand Claude Code and Codex spend: a local dashboard, conversation viewer, and CLI reports for your subscription quota.</strong>
</p>

<p align="center">
  <a href="https://www.npmjs.com/package/cctally"><img src="https://img.shields.io/npm/v/cctally.svg" alt="npm version"></a>
  <a href="https://www.npmjs.com/package/cctally"><img src="https://img.shields.io/npm/dm/cctally.svg" alt="npm downloads"></a>
  <a href="https://github.com/omrikais/cctally/blob/main/LICENSE"><img src="https://img.shields.io/github/license/omrikais/cctally.svg" alt="Apache-2.0 license"></a>
  <a href="https://github.com/omrikais/cctally/stargazers"><img src="https://img.shields.io/github/stars/omrikais/cctally.svg" alt="GitHub stars"></a>
</p>

Your Claude Code plan meters you with a percentage that creeps up all week. cctally reads your local session logs and turns that percentage into dollars: what each percent of quota costs you, whether you are on track to cap before the reset, and where the spend is going. It does the same for OpenAI's Codex CLI. Everything runs on your own machine, against your own data. No account, no API key, and nothing is uploaded.

> **Claude cost coverage:** Claude dollar and token totals are
> [transcript-derived lower bounds](docs/claude-cost-coverage.md), not exact
> `/usage` billing totals. Claude Code can bill title-generation and
> prompt-suggestion/side-query requests without retaining usable model/token
> fields. cctally does not guess the missing amount. Codex accounting uses a
> different retained source and is unaffected.

<p align="center">
  <img src="docs/img/dashboard-desktop.png" alt="cctally dashboard, desktop view" width="900">
</p>

<!-- cctally:latest-stable:begin -->
**Latest stable: v1.130.0** (2026-12-31)

Highlights from the `v1.129.1` to `v1.130.0` stable upgrade:

- `cctally antigravity quota reset` lists the times cctally found that Google gave Antigravity quota back before a window ended. It can add one that cctally missed and take back a wrong one.
- In `cctally dashboard`, the Antigravity Current Week details step through earlier weeks, and Recent Alerts lists Antigravity quota alerts beside the budget ones.
- When Google gives Antigravity quota back inside a window, or moves its reset time, the quota views, the forecast and the alerts now count the time after it on its own. Each alert threshold can then fire once more.

[See every change in this stable upgrade](https://github.com/omrikais/cctally/releases/tag/v1.130.0)
<!-- cctally:latest-stable:end -->

## Quick start

Requirements: Python 3.11+, macOS or Linux, and Claude Code and/or OpenAI's Codex CLI installed and run at least once.

```bash
# Homebrew (macOS / Linux)
brew install omrikais/cctally/cctally && cctally setup

# or npm
npm install -g cctally && cctally setup

# or from source
git clone https://github.com/omrikais/cctally && cd cctally && ./bin/cctally setup
```

The reporting commands work immediately on your existing logs, before any setup. Running `cctally setup` once adds the Claude hooks and native Codex handlers that keep each provider's local quota observations current as you work.

```bash
cctally daily              # cost by day: your first table
cctally dashboard          # opens http://127.0.0.1:8789
cctally setup --status     # verify the install
```

Install details (symlinks, PATH, Python version) live in [docs/installation.md](docs/installation.md). Every release ships to an opt-in beta channel first; see [docs/commands/update.md](docs/commands/update.md#beta-channel).

## The live dashboard

`cctally dashboard` serves a local web app that updates live as you work, with no refresh and no polling. Panels cover the current week, the forecast, the cost trend, sessions, 5-hour blocks, projects, and alerts. Any panel expands into a focused view, sessions are searchable, and every report can be exported as shareable Markdown, HTML, or SVG with project names anonymized by default. It stays on your machine unless you choose to open it to your network.

<table>
  <tr>
    <td>
      <img src="docs/img/dashboard-modal.png" alt="Dashboard with trend modal open">
      <br><em>Any panel expands into a focused view: here, twelve weeks of cost per percent.</em>
    </td>
    <td>
      <img src="docs/img/dashboard-warn.png" alt="Dashboard in warn state">
      <br><em>When the forecast projects a cap before the weekly reset, the modal turns amber.</em>
    </td>
  </tr>
  <tr>
    <td colspan="2" align="center">
      <img src="docs/img/dashboard-mobile.png" alt="Dashboard on phone" width="350">
      <br><em>The same dashboard, reflowed for your phone.</em>
    </td>
  </tr>
</table>

See [docs/commands/dashboard.md](docs/commands/dashboard.md).

## Conversation viewer

The dashboard's Conversations tab is a read-only reader for your Claude Code and Codex transcripts. A searchable rail lists every conversation with its source, project, branch, models, and cost; the reader shows the full turn-by-turn flow with reasoning, tool calls, and per-turn cost. Subagent runs render as nested threads, and the open conversation live-tails as you work. It never modifies your transcripts, and it never leaves your machine.

<p align="center">
  <img src="docs/img/conversation-reader.png" alt="Conversation viewer: rail, threaded reader, and outline" width="900">
</p>

<p align="center">
  <img src="docs/img/conversation-mobile.png" alt="Conversation viewer on a phone" width="300">
  <br>
  <em>The same reader on your phone.</em>
</p>

## Cost per 1% of quota

The signature view. `cctally report` reframes each week's spend as dollars per percent of quota used, so you can watch your spending efficiency trend week over week instead of staring at a raw percentage.

<p align="center">
  <img src="docs/img/cli-report.svg" alt="cctally report: dollars per 1% weekly trend">
</p>

See [docs/commands/report.md](docs/commands/report.md).

## Forecast, budget, and alerts

`cctally forecast` projects where your weekly percentage lands at the next reset and tells you the daily budget that keeps you under the cap. `cctally budget` tracks a dollar target per provider over a calendar period. Native desktop notifications fire the moment you cross a percent, 5-hour, or budget threshold, so a runaway week cannot sneak up on you.

<p align="center">
  <img src="docs/img/cli-forecast.svg" alt="cctally forecast: will I cap this week?">
</p>

See [docs/commands/forecast.md](docs/commands/forecast.md), [docs/commands/budget.md](docs/commands/budget.md), and [docs/commands/alerts.md](docs/commands/alerts.md).

## 5-hour blocks

Claude Code's quota also runs on rolling 5-hour windows. `cctally blocks` and `cctally five-hour-blocks` break usage down per window, anchored to the real API resets, with model and project rollups.

<p align="center">
  <img src="docs/img/cli-five-hour-blocks.svg" alt="cctally five-hour-blocks: 5h analytics with model breakdown">
</p>

See [docs/commands/blocks.md](docs/commands/blocks.md) and [docs/commands/five-hour-blocks.md](docs/commands/five-hour-blocks.md). All Claude commands are also under `cctally claude`, with the same names as for Codex and Antigravity; see [docs/commands/claude.md](docs/commands/claude.md).

## Codex

If you also use OpenAI's Codex CLI, cctally tracks it with the same depth. `cctally codex daily`, `monthly`, and `session` are drop-in replacements for the ccusage codex commands, reading from your local `~/.codex/sessions/`, archived threads in `~/.codex/archived_sessions/` included. `cctally codex weekly` shows each 7-day quota week with the percent used and the cost of one percent, `--calendar-weeks` shows calendar weeks, and `--current-window` reports the quota window you are in now. `cctally codex quota` shows your native Codex rate limit windows.

<p align="center">
  <img src="docs/img/cli-codex-daily.svg" alt="cctally codex daily: Codex cost by day">
</p>

See [docs/commands/codex.md](docs/commands/codex.md) and [docs/commands/codex-quota.md](docs/commands/codex-quota.md).

## Antigravity

If you use Google Antigravity (the App, the CLI or the IDE), `cctally antigravity daily`, `weekly`, `monthly` and `session` report its usage from the conversation stores those clients keep under `~/.gemini/` (`weekly` by quota week, with the percent used), and `cctally antigravity project`, `diff`, `range-cost`, `cache-report`, `report` and `explain` analyze it. `project`, `diff`, `range-cost`, `cache-report`, `report` and `explain` also accept `--source antigravity` or include it in `--source all`. Stores are copied before they are read, so Antigravity's own files are never changed, and each call is counted once even when it appears in a backup or a second store. Antigravity totals count only calls retained locally (a lower bound), and Cost is a dated API-equivalent list price, not a subscription charge.

To track the Antigravity quota the `agy` CLI shows (Gemini and third-party, 5-hour and weekly), run `cctally setup --antigravity` once; it registers cctally as `agy`'s status line, keeps any status line you already had, and `--uninstall` puts it back (byte for byte when nothing else changed the file). `cctally antigravity quota` then shows history, current status, forecasts and reset cycles, quota alerts fire through the usual notifier, and `cctally budget --vendor antigravity` sets a vendor-wide Antigravity budget.

See [docs/commands/antigravity.md](docs/commands/antigravity.md), [docs/commands/antigravity-quota.md](docs/commands/antigravity-quota.md) and [docs/antigravity-cost-coverage.md](docs/antigravity-cost-coverage.md).

## Terminal UI

Prefer to stay in the terminal, or working over SSH? `cctally tui` is the Claude-only, bugfix-only terminal dashboard. It remains supported, but it does not track newer web-dashboard capabilities and is not part of cross-provider parity. It is the one feature that needs the optional `rich` library; everything else runs on a plain Python install.

<p align="center">
  <img src="docs/img/cli-tui.svg" alt="cctally tui: live terminal dashboard">
</p>

See [docs/commands/tui.md](docs/commands/tui.md).

## ccusage compatibility

cctally started as a local replacement for [ccusage](https://github.com/ryoppippi/ccusage) and stays drop-in compatible: `cctally claude <cmd>`, `cctally codex <cmd>` and `cctally antigravity <cmd>` accept your ccusage commands verbatim. It is also fast: first table on 30 days of session data took about 2.6 seconds against about 31 seconds for ccusage (about 12x, measured 2026-05-05; methodology in [bench/README.md](https://github.com/omrikais/cctally/blob/main/bench/README.md)).

## Privacy

Everything runs locally against your own `~/.claude`, `~/.codex` and `~/.gemini` data; session content is never uploaded. The only telemetry is an anonymous, opt-out install-count beat (a rotating one-way token, the version, and a coarse OS family, at most once a day). Turn it off any time with `cctally telemetry off`. The full transparency page is [docs/telemetry.md](docs/telemetry.md). Installed copies also download [new model prices](docs/commands/config.md#model-price-updates) as one plain public file and send nothing about you or your usage.

## Documentation

- [Installation](docs/installation.md): symlinks, status-line wiring, Python version.
- [Configuration](docs/commands/config.md): every setting `cctally config` accepts, its default, and whether the dashboard can change it.
- [The config.json file](docs/configuration.md): file shape, reserved collector keys, week-start rules.
- [Architecture](docs/architecture.md): data flow, caches, week boundaries.
- [Telemetry](docs/telemetry.md): the anonymous install-count beat, in full.
- [Command reference](docs/commands/): one page per subcommand.

## License

Apache 2.0. See [`LICENSE`](LICENSE).
