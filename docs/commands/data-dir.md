# `cctally data-dir`

Show where cctally keeps its data, or move it to another folder or disk.

## Synopsis

```bash
cctally data-dir [--json]
cctally data-dir move <folder> [--yes] [--json]
cctally data-dir move --default [--yes] [--json]
```

## Purpose

cctally keeps its databases, its journal and its settings in `~/.local/share/cctally`. The folder can grow to many gigabytes. If your internal disk is full, you can keep it on another disk.

- **New installation:** name the folder at setup: `cctally setup --data-dir /Volumes/Big/cctally`. See [setup.md](setup.md#choosing-the-data-folder---data-dir).
- **Existing installation:** move it with `cctally data-dir move`.

In both cases `~/.local/share/cctally` becomes a link to the new folder, so every command, hook and status line keeps working. Your Claude Code, Codex and Antigravity session files are not touched.

## Moving

1. Stop a running dashboard or TUI. Other cctally commands finish by themselves.
2. Preview the move. This changes nothing:

   ```bash
   cctally data-dir move /Volumes/Big/cctally
   ```

   It shows the source, the target, the size, the free space, and everything that stands in the way.
3. Move:

   ```bash
   cctally data-dir move /Volumes/Big/cctally --yes
   ```

4. Start the dashboard again.

To come back to the usual place, run `cctally data-dir move --default --yes`.

On the same disk the folder is renamed, which takes a moment. On another disk everything is copied, and the copy is read back and compared before cctally uses it. A large folder can take many minutes, and the command prints its progress. cctally switches to the new folder in one step at the end, so the old folder stays in use until the copy is complete.

While a move runs, cctally records nothing. Quota readings from that time are lost. Token usage and cost are read from the session files afterwards, so they are complete.

If Antigravity was set up while `CCTALLY_DATA_DIR` was set, it writes to its folder directly. The move then refuses and prints the commands to remove that registration first and to add it again afterwards.

## What stays behind

After a copy the original stays on the old disk, write-protected. cctally never uses it again and never deletes it. The move and `cctally data-dir` print its path, its size and a command that removes it, for example:

```bash
chmod -R u+rwX /Users/you/.local/share/cctally.original-20261229T101500Z && rm -rf /Users/you/.local/share/cctally.original-20261229T101500Z
```

Use the printed command. A plain `rm -rf` fails, because the files are write-protected. Check first that cctally shows your history from the new folder. The space on the old disk is free only after you remove the original.

A rename leaves nothing behind.

## If a move is interrupted

After a crash, a power cut or Ctrl-C, exactly one folder is still in use and no data is lost. Run the same command again: it takes back or finishes the interrupted move and then goes on. `cctally data-dir` and `cctally doctor` show the command.

A copy that was cut off can stay on the target disk, named `<folder>.incoming-<id>`. Nothing uses it. `cctally data-dir` names it with the command that removes it. If that disk was disconnected during the copy, the move prints the path and the command instead, for when you connect it again.

## If the disk is disconnected

cctally does not start again with an empty history. Commands stop with exit code 3 and name the missing folder, hooks do nothing, and the status line shows only what Claude Code itself reports, without today's cost, the block cost and the burn rate. A running dashboard stops within about ten seconds. Connect the disk, and everything continues. Usage from the time in between is read from the session files.

- **The disk or the folder has a new name:** `cctally setup --data-dir <new path>`.
- **You restored the folder from a backup:** `cctally setup --data-dir <restored folder>`.
- **The data is gone for good, and the original of a move is still there:** `cctally data-dir` prints one command line that makes that copy the data folder again. It has your history up to the move. Usage after that is read from the session files, and the quota readings after it are lost.
- **The data is gone for good, and there is no copy:** `cctally data-dir` prints which link and file to remove to start again.

On macOS, an app that has no permission for removable volumes cannot read the folder. Allow the terminal or app that runs cctally under System Settings > Privacy & Security > Files and Folders. cctally also has to be able to open your home folder itself, because it locks that folder so that a move and a running command never overlap.

## Folders that are not suitable

- **The top of a disk**, such as `/Volumes/Big`. Name a folder on it, so that cctally notices when the disk is away.
- **A folder that is not empty**, or that is inside the current data folder or contains it.
- **A copy that an earlier move left.**
- **A folder inside `~/.claude`, a Codex home or an Antigravity folder.**
- **A disk that cannot lock a folder or keep it private to you.** This can happen with network shares and exFAT disks. cctally tests this on the target disk before it moves anything.
- **A disk with too little space.** A copy needs the size of the data and 5% more.

A folder that a cloud service syncs is a bad choice as well. cctally cannot detect it, and syncing a live database can damage it.

## Options

| Option | Meaning |
| --- | --- |
| `<folder>` | The new data folder. The folder above it has to exist |
| `--default` | Move back to `~/.local/share/cctally` |
| `--yes`, `-y` | Move now. Without it, `move` only shows a preview |
| `--json` | Machine-readable output, `schemaVersion: 1` |

`cctally data-dir --json` has `state`, `source`, `defaultPath`, `folder`, `problem`, `nextStep`, `moving`, `unfinishedMove`, `leftovers` and `retained`. `state` is `default`, `link`, `recorded`, or the reason why the folder cannot be used: `missing`, `denied`, `mismatch`, `split`, `lost-link` or `record-invalid`. Each entry of `retained` has a `removeCommand`, and while the data folder is missing a `useAgainCommand`, which is null otherwise.

`cctally data-dir move --json` has `status`: `preview`, `moved`, `unchanged` or `refused`. A refusal has `blockers`, each with a `code` and a `message`.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Done, or a preview with nothing in the way |
| 2 | Unsuitable folder or wrong usage. Also under `CCTALLY_DATA_DIR` and from a git checkout |
| 3 | The data folder cannot be used, or the move was refused because of the current state, or it failed |

## Notes

- `CCTALLY_DATA_DIR` still selects a folder for one command. This command does not change that folder.
- The choice is recorded in `~/.local/share/cctally-location.json`, and the folder carries a small `.cctally-data-dir.json`. They let cctally recognize the right folder. An installation that never chose a folder has neither file.
- Naming the folder that is already in use is safe. It finishes the write protection of an original if that was interrupted, and otherwise changes nothing.

## See also

[setup](setup.md) · [doctor](doctor.md) · [db](db.md)
