# Bivia advisory example

This offline-first example asks Bivia whether public evidence is consistent with
one acceptance criterion. The included Seed and evidence are synthetic public
examples, not real task transcripts. It uses Ouroboros's `Seed.model_validate`
and `SeedContract.from_seed` to select the effective contract criterion. The
result is advisory only: it does not approve work, evaluate a Seed, route a
model, or change any configuration. Abstention, missing evidence, and invalid
responses are never approvals.

From the repository root, with the existing development environment installed:

```sh
.venv/bin/python -m examples.bivia --criterion 1
```

The command makes no request. It prints the exact canonical UTF-8 JSON and its
SHA-256 digest. Criteria are numbered from 1. `--seed` and `--evidence` accept
JSON files in the same formats as the supplied examples. Each selected criterion
must occur once in the contract and have exactly one nonempty evidence entry.
Only its criterion text and evidence text are sent in the state; other criteria,
seed metadata, and evidence metadata are excluded. Before sending, review the
entire preview and ensure both strings are public and suitable for disclosure.

To explicitly send the exact reviewed request, set `A8_API_KEY` in the
process environment and run:

```sh
.venv/bin/python -m examples.bivia --criterion 1 --send --sha256 REVIEWED_SHA256
```

Replace `REVIEWED_SHA256` with the digest from the preview. The command rebuilds
and checks the digest before reading the key or sending. It posts once over HTTPS
to `https://api.articul8.ai/bivia/decide` with a bearer token, with no redirects
or retries, a ten-second socket timeout and a 64 KiB response limit. It never
prints the key or server error bodies. It validates the decision envelope and
prints `consistent`, `conflicting`, or `abstained` as an advisory outcome;
errors exit nonzero. No live call is needed for the offline tests:

```sh
.venv/bin/python -m unittest tests.unit.examples.test_bivia
```
