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
it passes the file's path to `docker run --env-file`. Offline runs and review decisions get no
env file and no network. Runs and decisions mount `logs/` (traces) and `output/` (the paused
state in `output/checkpoints.db` and approved exports in `output/reports/`).

## Image

Runs use the Docker image named by `TRIAGE_IMAGE`, default `triage:latest` (build it from the
current code with `docker build -t triage:latest .`; the human review step needs it). To use
another tag:

```bash
TRIAGE_IMAGE=triage:other-tag python3 ui/server.py
```

## Modes

- **Live** runs `investigate <INC> --mode real-provider` in Docker, as in the main README. The
  UI tails the new JSONL trace in `logs/`. If no trace file appears, it falls back to the
  `--progress` lines on stderr. The stdout verdict line and the exit code are shown at the end.
  One run at a time, stopped after 300 s (a run with the gateway unreachable takes about 4 min to reach MINIMUM). The gateway chip runs `llm-check` and is shown in
  Live mode only.
- **Offline** is the same command with `--mode offline-scripted` (scripted model). Its scope
  check uses only the keyword rules; the semantic step (bge-m3 embeddings,
  `src/triage/scope_semantic.py`) runs in Live mode. The Steps list shows which step decided,
  and a refusal's card says "Refused by" keyword rules or meaning check, with the closest
  labeled examples.
- In both, a FULL or PARTIAL draft pauses at **Awaiting review** (review is on by default, as in
  the CLI). The Report panel then shows a review form: reviewer name, a reason (required to
  reject), and **Approve and export** / **Reject**. The page sends `POST /api/review`, which runs
  `triage review <run_id> --reviewer ... --decision ...` in a new container, appends to the
  same trace and redraws the graph: Approved → EXPORTED (or EXPORT BLOCKED), REJECTED, or
  EXPIRED (decided more than 24 hours after the pause). A run can be decided once. MINIMUM and
  REFUSED runs end as before. The endpoint accepts only JSON from this page's origin and checks
  the same input rules as the CLI.
- **Replay** plays a saved trace from `evaluation/traces/` or `logs/` in its original step order.
  Nothing is re-run. A replay never decides a review; a paused run shows the `triage review`
  command instead. Below the graph, the test-case table shows one results file from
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

`ui/tests/fixtures/review_approved.jsonl` and `review_rejected.jsonl` are two offline traces
(scripted model) of a paused FULL draft that was then approved or rejected; the review tests
use them and never start Docker.

`ui/tests/fixtures/progress_lines.json` holds the output of `triage.progress.format_progress`
over the four committed traces. It was produced inside the image, and the replay's progress
lines are checked against it.
