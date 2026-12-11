# Seed record inputs

The four `*_reading.json` and `*_build.json` job inputs mirror the platform copies in
`simulate/tests/golden/seed_record_inputs/`. Update both copies together.

The `*_record.json` files are the kit's pinned expectations: the record `record_for` returns
for each agent, digests included as lowercase SHA-256 hex. A reading and the build it seeds
are separate jobs with their own job and run IDs, and both must produce this same record.
