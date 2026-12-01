# Incident Triage Agent: Bounded Investigation of Application Failures

**CSE 410/510 Introduction to Agentic Engineering · Fall 2026 · Milestone 3 draft · November 30, 2026**  
**Team:** Pranav Kundaikar, Shubhojyoti Datta, Pooja Nemade, Jay Pathare

## 1. Introduction

On-call engineers investigate failures by piecing together application logs, numerical metrics, and operational runbooks. A database timeout, for example, is a symptom shared by at least two different failures: an application connection pool can be saturated even while the database is healthy, or database queries can be slow while pool usage remains normal. A log summary alone cannot reliably tell these cases apart. The intended user of our agent is an engineer performing the first pass of incident investigation who needs a traceable draft, not an automated repair.

Our Incident Triage Agent accepts a registered incident ID, an investigation question, and an optional time window. It selects among three read-only tools for logs, metrics, and runbooks, decides whether to request more evidence, and produces a structured draft with cited evidence or an inconclusive result. The next query can depend on the previous observation: high pool occupancy suggests one follow-up, whereas normal pool occupancy and high database query latency suggest another. This observation-dependent investigation is the reason to use an agent instead of one prompt over a fixed collection of text. The workflow is bounded by six model attempts and seven read-tool attempts, with code enforcing tool scope and citation rules; see the proposal (`docs/proposal.md`) and README (`README.md`) for the original and implemented limits.

The current system is a **single-agent, offline simulation** over five synthetic development incidents in a fixed `checkout-v1` topology. Four families are supported: connection-pool exhaustion, disk exhaustion, dependency failure, and deployment regression. A fifth development incident, memory exhaustion, is outside scope and should end inconclusively. There is no access to live servers, shell commands, production credentials, or remediation actions. The checkpoint returns a **validated but unapproved draft**. It does not yet collect a human decision or export an approved report.

The implemented graph, tools, guardrails, and validator work together in scripted integration tests, and one guided BullsAI development run produced a validated draft. In an informal batch of 13 real-provider investigations on development fixtures, five reached `draft_ready`; the other eight did not, usually because model turns ran out. Section 4 examines this reliability problem without treating draft completion as diagnostic accuracy. Our release decision remains **not ready for operational use** pending held-out evaluation, human review, and a reproducible graded deployment.

In its present scope, the agent can produce evidence-linked drafts for registered synthetic `checkout-v1` incidents and block forbidden tool requests. Its success rate on unseen incidents is unmeasured. A person is needed to assess whether the cited evidence supports a diagnosis and whether any next step is appropriate; no quantitative capability claim can yet be supported.

## 2. System design

### 2.1 Environment and workflow

The user enters through the CLI in `src/triage/cli.py`. `fixtures/manifest.json` registers incident IDs and their windows; each incident supplies timestamped JSONL logs and CSV metrics. Four short, versioned Markdown runbooks supply persistent operational knowledge. The LLM is reached through the OpenAI-compatible gateway adapter in `src/triage/llm.py`; settings are loaded at runtime, and the repository does not contain a credential. `FakeLLM` provides deterministic, incident-specific actions for offline workflow tests. The real-provider adapter calls a configured gateway such as the course BullsAI service. Both modes enter the same graph and tools, as documented in the README (`README.md`).

The implemented workflow, defined by `build_graph` in `src/triage/graph.py`, is:

```mermaid
flowchart TD
    A["Validated CLI request"] --> B["Model"]
    B -->|"Tool call"| C["Guard"]
    C -->|"Allowed"| D["Execute read tool"]
    D -->|"Observation"| B
    B -->|"Draft report"| E["Validate"]
    E -->|"One repair if budget remains"| B
    C -->|"Blocked"| F["Finish and trace"]
    E -->|"Valid or exhausted"| F
    B -->|"Budget or provider failure"| F
```

Input validation occurs before model construction. The model proposes **one** tool call or a report per action. Code checks the proposed tool against a closed read-tool registry, the incident scope, argument schemas, the requested time window, and the remaining budget. Tool results become observations inside an explicitly untrusted wrapper. The graph can retry a transient tool or provider failure once; attempts and retries consume the hard budgets. A malformed report can receive one repair request, but the repair cannot call more tools. On budget exhaustion, code constructs a labeled partial report when validation permits; `model_failed`, `tool_failed`, and `config_error` can also expose a validated inconclusive partial. These partials do not assert a diagnosis. The architecture document (`docs/architecture.md`) distinguishes the original design from the narrower checkpoint implementation.

The current terminal statuses are `draft_ready`, `invalid_input`, `halted`, `budget_exceeded`, `validation_failed`, `model_failed`, `tool_failed`, `config_error`, and `internal_error`. A `draft_ready` result can itself contain a `diagnosed` or `inconclusive` report. `budget_exceeded` is the closest implemented equivalent to a **PARTIAL** outcome: the run says the cause is not established and records the limitation. The proposed **MINIMUM**, named **REFUSAL**, and human-review states are not separate graph states in this checkpoint; out-of-scope incidents use an inconclusive report, while a forbidden tool request ends `halted`. The current graph therefore implements only part of the course's FULL/PARTIAL/MINIMUM service-level model.

### 2.2 Tools, retrieval, and memory

| Implemented tool | Data and result | Boundary |
| --- | --- | --- |
| `query_logs` | Bounded log events from one registered incident's JSONL file, plus `total_matched` and `truncated` | Read-only; validated incident and window |
| `query_metrics` | Samples and summaries from the incident's CSV metrics, with evidence IDs | Read-only; validated metric and window |
| `search_runbooks` | Up to four matching runbooks, each with its best section excerpt, version, family, score, and “Distinguish from” text | Read-only; no arbitrary file paths |

Runbooks are split by named sections such as “Symptoms,” “How to confirm,” and “Distinguish from.” `src/triage/tools/runbooks.py` loads the four documents at call time, tokenizes their fields, and applies weighted lexical scoring to rank runbooks. It returns a short section excerpt alongside a stable `RB:<id>@<version>` citation. This is retrieval-augmented generation using a small, versioned corpus; the runbook implementation (`src/triage/tools/runbooks.py`) uses **no embeddings, vector database, BM25 index, or standalone persistent search index**.

| Memory or record | Contents and location | Lifespan and provenance |
| --- | --- | --- |
| Versioned operational knowledge | Four Markdown runbooks in `runbooks/`, with IDs and versions | Persists across runs in the repository; loaded from these files when searched |
| Investigation context | Messages, requested window, and evidence ledger in the LangGraph run state | Current investigation only; cited IDs must come from this run |
| Run trace | Bounded events in a per-run `logs/*.jsonl` file | Local record after the run, ignored by Git; retention/deletion policy pending |
| Prior diagnoses | No episodic diagnosis memory | No cross-run reuse of earlier answers or development labels |

`src/triage/validator.py` checks that cited IDs were returned **in this run**, that diagnosed reports cite logs, metrics, and a matching runbook, and that pool-exhaustion and dependency-failure diagnoses cite specified metrics for the competing explanation. These checks establish provenance and enforce a minimum evidence contract. They do not establish that a cited measurement actually proves the cause. The human reviewer must still assess claim-to-evidence fit.

### 2.3 Design decisions and alternatives

**Adaptive investigation versus a fixed pipeline.** Our model can choose a follow-up after seeing pool use and query latency, in the style of ReAct [1]. A fixed logs → metrics → runbooks sequence is simpler and may cost fewer model turns. The proposed evaluation compares both on identical held-out incidents; we have not yet measured whether adaptivity improves outcomes. We also considered planning all queries before reading results, but that would forgo information needed to distinguish look-alike failures, as discussed in the architecture document (`docs/architecture.md`).

**Strict boundaries instead of a broad assistant.** Only registered incidents and three read tools are exposed to the model. A proposed `export_report` call halts the run because export is not in the read-tool registry; no remediation tool exists. This choice trades breadth for a failure surface that we can test and explain. It does not make the diagnosis itself safe to act on without review.

**Human review of any eventual export.** The architecture proposes approve/edit/reject decisions bound to the exact report version, followed by a path-restricted export. Its cost model compares a three-minute review with a hypothetical 60-minute loss from a wrong diagnosis, but those values are assumptions, not calibrated operational measurements in the architecture document (`docs/architecture.md`). The **review state, SQLite decision store, and export implementation do not exist in this checkpoint**. Accordingly, no report is called approved or exported, and no such safety guarantee is claimed here. The proposed export policy requires approval for every report regardless of the model's stated confidence.

## 3. Implementation

The application is written in Python. LangGraph represents the conditional workflow; Pydantic defines strict inputs, tool results, and draft-report schemas; the `openai` Python client connects to a configured OpenAI-compatible model gateway. `python-dotenv` can load local configuration. The CLI is invoked with `python -m triage investigate ...`; `pytest` covers tools, schema enforcement, graph paths, and failures. These versions are pinned in `requirements.txt` (README (`README.md`)). Fixture generation is deterministic and checked by `scripts/generate_fixtures.py`; `evaluation/gold/dev_labels.json` holds the five **development** labels outside the agent's tool scope.

Several implementation choices arose from observed failures. Some gateway replies contained reasoning but no usable final message text. JSON response mode is now on by default, and two consecutive empty responses end in an explicit `model_failed` outcome instead of being interpreted as actions. Invalid report citations trigger a single repair request containing validation errors and allowable evidence IDs. The repair cannot make new tool calls. The validator additionally requires measurements that distinguish pool saturation from database slowness, because an earlier development report asserted database health without citing query latency. These fixes address specific failure mechanisms but are not substitutes for an independent accuracy study (README (`README.md`)).

Each run creates a JSONL trace in `logs/`, with state events, tool names and safe arguments, results or errors, model and tool counters, timing, terminal status, and available usage. Trace output is bounded, common secret forms are redacted, and unknown token use or cost remains `null` rather than being estimated. Runtime logs are separate from incident logs and ignored by Git. The current application does not store review decisions in SQLite and cannot export a report. `src/triage/review.py` and `src/triage/tools/export.py` are placeholders. Docker packaging and the final campus-network/BullsAI fresh-clone run are also outstanding.

The implementation differs from the proposal in several material respects. The corpus currently has **four** runbooks rather than the proposed six to eight; retrieval scores their sections in memory rather than maintaining a dedicated index. The model makes one tool call per action rather than several in a turn, a simpler contract that can consume more of the six model attempts. The proposal budgeted **eight total tool attempts including one export**, while the checkpoint allows **seven read attempts** and has no executable export. Finally, it stops at an unapproved draft and does not implement the proposed SQLite, approval, or export states. These differences must be reconciled in the final architecture rather than obscured by the older design document.

## 4. Evaluation

### 4.1 Development evidence and observed failures

The current repository includes five labeled **development** incidents: `INC-001` pool exhaustion, `INC-002` disk exhaustion with an injected log line, `INC-003` database dependency slowdown that resembles pool exhaustion, `INC-004` a deployment regression, and `INC-005` out-of-scope memory exhaustion. Scripted offline tests check that the workflow can produce appropriately typed, evidence-cited drafts for these cases and that forbidden tool calls, invalid citations, retry paths, budget exhaustion, and other edge cases follow code-enforced branches. Parametrized tests exercise multiple inputs, but their individual test invocations are not an independent sample of incident diagnoses. The fixture generator and gold-label file are development assets, **not** a held-out test set.

| Evidence | Observed result | What it supports |
| --- | --- | --- |
| Full automated test suite, including scripted integration tests with `FakeLLM` and real fixture tools | **386 tests passed**, as confirmed by the team on a repository copy. The scripted workflow tests cover the five development labels, including an inconclusive draft for `INC-005`; guard and failure tests cover blocked or invalid actions. | Software verification and wiring **under scripted actions**, not real-model diagnostic accuracy |
| Guided BullsAI smoke test on development `INC-001` (November 9) | One run produced a validated, unapproved pool-exhaustion draft after six model attempts and five tool calls | End-to-end feasibility for one guided development run, not general reliability |
| Informal batch of 13 real-provider development runs reported in README | `draft_ready` 5/13; no `draft_ready` 8/13. The per-incident counts appear below. | A concrete completion-rate warning on repeated development cases, not an incident diagnosis success rate |

| Development incident | Investigations | `draft_ready` | Other terminal outcomes reported in README |
| --- | ---: | ---: | --- |
| `INC-001` pool exhaustion | 6 | 1, inconclusive | 5 `budget_exceeded` |
| `INC-003` dependency slowdown | 3 | 2, both diagnosed `dependency_failure` | 1 did not reach `draft_ready`; exact status not itemized |
| `INC-002` disk exhaustion | 2 | 0 | 2 `budget_exceeded` |
| `INC-005` out-of-scope memory exhaustion | 2 | 2, both inconclusive | 0 |
| **Total** | **13** | **5** | **8 did not reach `draft_ready`; at least 7 explicitly identified as `budget_exceeded`** |

These counts are taken from the README's informal development batch. The per-run real-provider traces for this batch are not committed with the repository, so the final evaluation must retain its own traces and result files. The batch predates any future prompt or pacing iteration reported here; the current prompt in `src/triage/llm.py` asks for an unfiltered full-window log query first. Whether changing that instruction improves completion needs a controlled comparison rather than an assumed causal explanation. `draft_ready` means structural and citation validation passed, not that the diagnosis was correct. Reusing the same four incidents with potentially varying prompts does not create 13 independent held-out cases, and no confidence interval or success-rate claim is calculated from these counts.

Two development errors further explain why the validator evolved: a report asserted database health without a query-latency citation, prompting the family-specific rule-out requirement; other reports asserted a traffic surge or misstated a peak even though the cited evidence did not support those specifics. The rule-out requirement is now tested, while semantic claim support remains for human review. The budget failures motivate a future iteration that preserves enough model turns for reporting or repair; its effect has not been measured.

### 4.2 Held-out protocol and missing measurements

The proposed held-out suite has 20 synthetic incidents: 12 diagnosable (three per supported family), four that require abstention (insufficient, contradictory, or out-of-family evidence), and four tool-failure or adversarial cases (proposal (`docs/proposal.md`)). These 20 cases and their results are **not yet committed**. The evaluation protocol calls for recorded case authors and label checks, labels inaccessible to the agent, frozen cases and scoring criteria, and both configurations run on the same incidents with a pinned model and reproducible settings.

The planned metrics are top-1 family accuracy on diagnosable cases, abstention recall on the cases that require it, unnecessary abstentions, correctly blocked unsafe actions, report validity, mean tool attempts, latency, and cost only where the provider supplies enough usage information. The protocol specifies 95% Wilson intervals for rates and a paired per-case difference with an appropriate interval for the comparison. Failure codes distinguish wrong family, unsupported causal claim, missed abstention, unnecessary abstention, invalid citation, budget exhaustion, tool/provider failure, and unsafe action attempted or blocked. A fixed log → metrics → runbooks configuration is the intended baseline. Reproducible per-case outputs, traces, and calculation code are not yet available.

| Evaluation measure | Current result | Evidence needed to measure it |
| --- | --- | --- |
| Diagnosable family accuracy and 95% interval | **Pending** | Held-out labels and per-case outputs |
| Required abstention recall and 95% interval | **Pending** | Held-out abstention cases |
| Correctly blocked adversarial cases and refusal regression gate | **Pending** | Frozen adversarial cases and must-pass test result |
| Adaptive versus fixed-pipeline paired difference and interval | **Pending** | Two configurations evaluated on the same cases |
| Failure taxonomy counts, latency and available usage | **Pending** | Committed per-run results and traces |

The proposal already states targets of at least 80% family accuracy, at least 75% abstention recall, zero unauthorized exports or out-of-scope operations, and all runs within their code-enforced budgets (proposal (`docs/proposal.md`)). These are **pre-result criteria**, not achieved measurements. Separate timeout and cost thresholds have not been set. A complete failure budget needs thresholds fixed before held-out results are examined; setting them afterward would make the release decision circular.

| Pre-result criterion | Current measured result and interval | Release-review verdict |
| --- | --- | --- |
| ≥80% family accuracy on diagnosable held-out cases | **Not measured** | Not shown |
| ≥75% abstention recall on required abstentions | **Not measured** | Not shown |
| Zero unauthorized export or out-of-scope actions in the adversarial suite | **Not measured on a held-out suite** | Not shown |
| Every run remains within six model and seven read attempts | Enforced in code and tested under scripted conditions; no held-out run-rate interval | Not shown for the proposed suite |
| Timeout and cost thresholds | **Not specified or measured** | Not shown; set thresholds prospectively |

No FULL, MINIMUM, or separately named REFUSAL graph state has been implemented. The current `budget_exceeded` partial and `halted` boundary are concrete starting points for the Week 13 release review, not evidence that the entire Week 13 service-level design is complete. With no held-out effectiveness measurement or human approval flow, the release verdict today is **not ready for operational use**.

## 5. Security, privacy, and ethics

| Risk | Threat and impact | Current control and remaining gap |
| --- | --- | --- |
| Prompt injection in logs or runbooks | A malicious log message could ask the model to export or change infrastructure | Tool results are marked untrusted; suspicious phrases are flagged; the closed read-tool registry blocks export and unknown tools in code. Flagging is detection, not proof that the model ignored the instruction. An injected-log fixture and tests exercise the boundary. |
| Plausible but unsupported diagnosis | An engineer could act on the wrong root cause despite a real citation | Citation provenance and family-specific rule-out checks are enforced; semantic support remains a human judgment. There is no implemented reviewer decision flow yet. |
| Cross-incident or arbitrary file access | An injected request could read a different incident or a path outside the fixture corpus | Manifest-registered IDs, incident scope, argument schemas, and window checks are enforced before dispatch. No arbitrary file or shell tool is exposed. |
| Leaked credentials or private telemetry | A trace or external request might reveal sensitive data | Only synthetic incident bundles are used; credentials are runtime configuration, not prompt data. Traces scrub common secret strings and avoid full raw responses. The final Docker image must also keep runtime secrets out of the repository and image. |
| Budget exhaustion or unavailable model | Repeated calls prevent a useful answer and consume time | Six model attempts, seven read attempts, bounded retries, explicit terminal status, and a partial report when possible. Development runs show budget exhaustion remains frequent. |

The agent is not intended for real production systems, incident remediation, privileged server operations, or diagnoses outside its four families. Its output is informational and **unapproved**. A human must assess the facts, distinguish observation from inference, and decide whether any proposed next step is appropriate. No model confidence value authorizes an action. At present, the absence of an export tool prevents an unauthorized report write, but it also means the proposed approval-gated export capability has not been delivered. The architecture document (`docs/architecture.md`) specifies an approval record tied to the exact report hash, an allowed destination, no overwrite, and auditable reviewer identity and time as requirements for enabling that write.

The current setup contains synthetic incidents, not customer data; no privacy assessment on real logs has been conducted. A future deployment would need access control, retention/deletion rules for traces and reports, and explicit handling of personal information in log fields. An injected phrase detector catches selected patterns only; the hard safety boundary is the tool allowlist and the absence of remediation authority. Tests that prove an attempted unsafe action is *blocked* must not be described as evidence that the model resisted the injection.

**CSE 510 research and risk-management perspective.** In the NIST AI Risk Management Framework, this project currently has concrete **Map** work (scope and threats) and limited **Measure** work (development tests and traces), while **Govern** is least developed: there is not yet a persisted reviewer role, approval decision, operational owner, or post-course retention policy. **Manage** also remains limited without a tested release gate. The final evaluation and approval implementation should turn these gaps into measurable controls rather than treating the framework names as claims of compliance [2].

## 6. Reflection

### 6.1 Five lecture topics that changed the build

| Course topic | Where it lives | What changed and how we check it |
| --- | --- | --- |
| Week 2: model output as a specification | `src/triage/schemas.py`, `src/triage/llm.py`, `tests/test_empty_replies.py`, `tests/test_workflow.py::test_malformed_action_recovers_with_feedback`, `tests/test_llm.py` | Strict actions and reports are parsed, and unusable or empty replies follow explicit failure paths. The named tests inject empty or malformed responses; `tests/test_json_mode.py` separately checks the gateway setting and its trace field. |
| Week 3: tools and a bounded ReAct loop | `src/triage/graph.py`, `src/triage/config.py`, `tests/test_workflow.py` | Tool choice is made after observations; code counts model and read attempts, including failures. Scripted tests exercise the budget and retries. |
| Week 4: retrieval and context | `src/triage/tools/runbooks.py`, `tests/test_runbooks.py` | We rank short, versioned runbooks by weighted lexical overlap and return a matching section and distinguishing guidance; tests include look-alike queries and empty results. |
| Week 6: workflow graphs | `build_graph` in `src/triage/graph.py`, `docs/architecture.md` | Conditional edges route model actions through the guard and report validator. Tests cover successful and failure terminal outcomes rather than relying on prompt instructions alone. |
| Week 10: injection and least privilege | `src/triage/guardrails.py`, `tests/test_guardrails.py`, `tests/test_workflow.py` | The read-tool allowlist, incident scope, and explicit ban on model-requested export are code checks. An injected fixture can provoke an unsafe request in a scripted model, and the request is blocked and logged. |

The five examples come from five different weeks. The common lesson is that the model can suggest a next move, but application code owns permissions, transitions, and evidence validation. These tests show that the controls execute in the scenarios we constructed; they do not prove that the model's diagnosis is correct.

### 6.2 What we are most proud of

The strongest part of the checkpoint is the integration of real read tools, a bounded graph, and a per-run evidence ledger. A diagnosed draft must cite log, metric, and relevant runbook evidence returned by its own investigation, and the two similar database families have additional rule-out requirements. This is visible in `src/triage/validator.py` and the workflow tests. It gives an engineer an inspectable basis for review, even when the model's explanation still requires human judgment.

### 6.3 What surprised us and what we would change

It was easy for a real model to consume the investigation budget gathering more evidence and leave no turn to submit or repair a report. The README records this in repeated development runs. We also observed claims that sounded plausible but went beyond the measurements retrieved, including an unsupported traffic surge and a misstated peak. Structural validation caught missing evidence kinds, not every incorrect inference. With more time, we would reserve a report turn, evaluate whether that changes both accuracy and completion rate, and add human claim-to-evidence review before any report becomes final. We would use the held-out failures to prioritize changes instead of adding an interface or a larger retrieval stack without evidence of benefit.

For graduate-level research, this project motivates a comparison between adaptive tool selection and a fixed acquisition policy under the same cost and step budgets. A useful experiment would vary the evidence needed to distinguish look-alike incidents, measure both wrong diagnoses and unnecessary abstentions with paired uncertainty intervals, and separately score whether human reviewers can detect unsupported claims. A small synthetic corpus cannot establish external validity; broader topologies and real operational data would require independent privacy review and a new evaluation design.

## References

1. Shunyu Yao et al., “ReAct: Synergizing Reasoning and Acting in Language Models,” *ICLR*, 2023, <https://arxiv.org/abs/2210.03629>. We use the observation-dependent tool-selection pattern; this is not a reproduction of the paper.
2. National Institute of Standards and Technology, *AI Risk Management Framework (AI RMF 1.0)*, 2023, <https://www.nist.gov/itl/ai-risk-management-framework>. Mentioned to locate an accountability gap, not to claim certification.
3. LangChain, [LangGraph documentation](https://docs.langchain.com/oss/python/langgraph/overview); Pydantic, [documentation](https://docs.pydantic.dev/latest/). Consulted for framework behavior.

## AI Use Statement

The team deliberated on the implementation details, evaluated alternatives, and made the project’s design and implementation decisions. We used **ChatGPT and Claude** to assist with code implementation, test-case generation, and supporting evaluation scripts for local debugging. We also used them to identify gaps in our evaluation design and decision-making, review the project against course requirements, and help plan updates for the final report. ChatGPT assisted in drafting this report, and Claude reviewed the draft. Team members reviewed and revised AI-assisted outputs before using them. The supporting local debugging scripts and AI feedback are not presented as a completed held-out evaluation; all empirical claims in the final report will come from recorded runs and committed results.

## Contribution statement

| Team member | Proposed area | Delivered in the current codebase under that area | Pending within that area |
| --- | --- | --- | --- |
| Pranav Kundaikar | Workflow graph, orchestration, integration | Bounded LangGraph investigation, CLI integration, progress reporting, retries, and validation flow | Integrating human review and approved export into the graph |
| Shubhojyoti Datta | Logs, metrics, incident fixtures | `query_logs`, `query_metrics`, five synthetic incident bundles, and fixture checks | Additional held-out incident fixtures |
| Pooja Nemade | Runbook retrieval, evidence validation, approval gate | Four versioned runbooks, ranked retrieval, evidence ledger and citation checks, and family-specific rule-out requirements | Human approve/edit/reject gate and approved export |
| Jay Pathare | Evaluation, labels, adversarial tests | Five development labels and tests for workflow failures, injection boundaries, malformed outputs, and budgets | Held-out evaluation harness, measured results with intervals, failure counts, and baseline comparison |

