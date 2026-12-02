# Incident Triage UI

A local web front end for the triage agent. The server uses only the Python standard library
and the page is plain HTML, CSS and JavaScript, so it works offline with the system `python3`.

## Start

From the repository root:

```bash
python3 ui/server.py            # http://127.0.0.1:8765
python3 ui/server.py --port 9000
```

The server binds to 127.0.0.1 only. It never reads `.env`. For live runs and the gateway check,
it passes the file's path to `docker run --env-file`. Offline runs get no env file and no network.

## Image

Runs use the Docker image named by `TRIAGE_IMAGE`, default `triage:frozen-dec2`:

```bash
TRIAGE_IMAGE=triage:latest python3 ui/server.py
```

## Modes

- **Live** runs `investigate <INC> --mode real-provider` in Docker, as in the main README. The
  UI tails the new JSONL trace in `logs/`. If no trace file appears, it falls back to the
  `--progress` lines on stderr. The stdout verdict line and the exit code are shown at the end.
  One run at a time, stopped after 300 s (a run with the gateway unreachable takes about 4 min to reach MINIMUM). The gateway chip runs `llm-check` and is shown in
  Live mode only.
- **Offline** is the same command with `--mode offline-scripted` (scripted model).
- **Replay** plays a saved trace from `evaluation/traces/` or `logs/` in its original step order.
  Nothing is re-run. Below the graph, the test-case table shows one results file from
  `evaluation/results/`, by default the file named in `evaluation/baseline.json`. A file that
  covers fewer cases than `evaluation/test_suite.json` is marked as a partial run. Click a case
  to see each check per run. "Replay this run" appears only when a saved trace is linked to the
  case by run id in a results file of the same agent version.

## Tabs

- **Run**: workflow graph, budget meters, one row per trace event, and the report.
- **Evidence**: baseline results, failure budget, and the v1 vs v2 comparison.
- **Guardrails**: `src/triage/guardrails.py` with its real line numbers and jump links to the
  main parts. `/api/source` serves only that file, takes no parameters, and returns
  "Source file not found" when it is missing.

## Tests

```bash
python3 -m unittest discover -s ui/tests -v
```

`ui/tests/fixtures/progress_lines.json` holds the output of `triage.progress.format_progress`
over the four committed traces. It was produced inside the image, and the replay's progress
lines are checked against it.
