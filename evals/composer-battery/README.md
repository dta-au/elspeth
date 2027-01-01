# Composer planner checks and historical path-quality reports

Use the planner tripwires to check fresh-session authoring. The three prompts come from the parity fixtures for `fork_coalesce`, `error_routing` and `linear_transform`. Each is sent through the ordinary Composer and checked against the captured planner evidence and expected topology. To test pipeline execution and resulting rows, use the [live acceptance runner](../../scripts/composer_acceptance/README.md).

Run the commands from the checkout root with its virtual environment and source paths active.

```bash
source .venv/bin/activate
export PYTHONPATH="$PWD/src:$PWD/elspeth-lints/src:$PWD"
```

## Run the planner tripwires

Use a provisioned Composer account, the deployed service's URL or local Unix socket, and its environment file for the model and budget settings recorded with the capture. Supply login credentials in a mode-600 `~/.elspeth-battery/credentials.json` file with `username` and `password` fields, or through `ELSPETH_EVAL_USER` and `ELSPETH_EVAL_PASS`. Choose a new round name for each measurement. The driver submits each prompt and polls its operation for up to about ten minutes. Live prompts go to the configured provider at the account’s expense. Use approved data and keep the captures private (`umask 077`).

```bash
python evals/composer-battery/drive_battery.py --tripwire --round ROUND \
  --base unix:///run/elspeth/uvicorn.sock --env-file deploy/elspeth-web.env
```

Read each fixture's result in `evals/composer-battery/runs/ROUND/_tripwire/tripwire.json`. To continue an interrupted round, repeat the command with `--resume`. Resume compares the saved Composer model and timeout with the live service, and checks the advisor model and both turn budgets against the supplied environment file. Choose a new round if a setting changed or an unfinished request lacks its saved configuration.

To delete this round's sessions that have complete local captures, use `--cleanup-only` in place of `--tripwire`. Use `--runs-dir` to select another capture root.

The [collector calibration](calibration/run_collector_calibration.py) separately checks the declared scope of a collector and the response to a URL-only request. Run the script with `--help` for its live configuration.

## Score a saved path-quality round

The 20 prompts, including the canary, and their scenario files describe the historical compose-loop measurement. Current fresh persisted sessions route to the planner. The version-0 loop scorer records a planner capture as a surface exclusion. The archived prompts and floors remain available for reproducing past rounds.

```bash
python evals/composer-battery/report.py --round ROUND
python evals/composer-battery/report.py --round ROUND --compare PREVIOUS_ROUND
```

`report.py` reads the captures under `evals/composer-battery/runs/` and writes per-run `score.json` plus the round's `report.json` and `report.md`. The headline rates pool eligible corpus runs. Read the exclusions, criteria and deviation ledgers alongside the rates. The canary and tripwires have separate results. Prompt hashes, corpus versions and comparison identities guard rescoring. A forced comparison across differing bindings is labelled in the report.

For an archived pair of planner and loop captures under `ROUND/_probe/`, call `evals.lib.battery_planner.score_probe_dir(Path("evals/composer-battery/runs/ROUND"))` with the path to the captured round. It writes `_probe/probe.json` and `_probe/probe.md`.

The historical report's degraded flag uses the number of non-optimal canary runs. The later calibration decision used exclusions, observed surface, stray text calls and whether at least one run reached its floor. Consult the dated [calibration record](calibration/README.md) when interpreting those results. The [corpus](corpus.md) and [scenarios](scenarios/) contain the original wording, expected graphs, option checks and floor derivations.
