# Antigravity fixture corpus v1

Every path, account, transcript and usage counter in this corpus is synthetic.
The manifest records the basis for each shape. `retained_shape` reconstructs a
subset of records observed in the named clients using invented data. The IDE
2.8.0 scenario includes its shared App store and an interrupted usage record.
`documented_shape` follows the published stdin contract. `synthetic_only`
marks a controlled case whose on-disk or runtime behavior requires separate
producer evidence. The quota manifest distinguishes the observed four-bucket payload, the documented
weekly example and synthetic variants. The hook fixtures identify the four
events witnessed on all three clients. See the [provider contract](../../../../docs/antigravity-parity.md)
for the scope of each observation.

## Regenerate

Run `bin/build-antigravity-fixtures.py --out /path/to/scratch/new-corpus` with a
new destination under an existing directory. Compare the generated
`manifest.json`, `inputs/` and `payloads/` against this directory. The builder
refuses an existing destination. It writes a stable SQLite engine marker and
keeps the database header in WAL mode. SQLite creates the WAL and SHM files in
scratch when an acceptance producer opens the controlled database.

The manifest's artifact paths are relative to this directory. A scenario's
`home` contains its synthetic `.gemini` tree. Extra homes provide staged
inputs for copy, relocation, pruning, and WAL checks. Copy these inputs to
scratch before opening the database or applying the changes.

## Compare with the physical population

`expected-population.json` lists synthetic physical attempts independently of
the builder and product decoder. For each attempt it gives the original row
or transcript line, any replicas, and raw counters. `null` marks an absent
wire field. The IDs in the ledger identify test cases. The source response IDs
inside the protobuf blobs are distinct evidence that tests can use to
reconcile an expected attempt. A JSONL record carries only the documented
subset of counters and has no response ID. Equal counters alone are
insufficient to match one attempt to another. The unresolved list names source
evidence that cannot establish a complete accounting attempt.

Run the WAL case by opening the scratch copy of `base-db` with a writer,
setting `PRAGMA wal_autocheckpoint=0`, then inserting the `gen_metadata` row
from `update-db` and committing. Leave that writer connected. The main file
contains row 10 and the WAL adds row 11. The focused test verifies that
distinction. Product acceptance must also check source fingerprints and
checkpoint progress.

For the retention case, ingest `original-db` first. Test relocation using the
separate copy, absence using an empty home, and pruning using `pruned-db`.
Those states supply different amounts of source evidence for the same
conversation. The staged copies model controlled inputs for a future reader.
