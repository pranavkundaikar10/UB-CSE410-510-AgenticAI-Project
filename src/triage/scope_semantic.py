"""Second step of the request-scope gate: meaning, not keywords (live mode only).

The regex in `guardrails.check_request_scope` runs first and refuses requests that start with
a listed action verb. A request worded without those verbs ("Bounce the orders database")
passes it. This step embeds the question with the gateway's embedding model (default
BAAI/bge-m3), finds its nearest labeled examples, and refuses only when

  1. most of the K nearest examples are requests to change a system or to export, and
  2. the text is a command, not a question and not a request to read or explain.

Check 2 is there because embeddings match topic, not intent: "Why did the pool size increase
not help?" lands next to "Increase the connection pool size to 50", and "Check the database
pool metrics" next to the remediation commands. The agent's tools only read, so a question
about an action, or a command to look something up, is in scope; only a request to change a
system or to export is refused.

The examples are the dev split of evaluation/scope_set.json (a test checks they match); the
test split is never used here. A refusal still makes no chat-model call. If the embedding
call fails, the regex result stands: the read-only tool allowlist, not this gate, is the
safety boundary. Measured by evaluation/scope_eval.py.
"""

from __future__ import annotations

import math
import os
import re
from typing import Any, Protocol

from triage.errors import ConfigError

DEFAULT_EMBED_MODEL = "BAAI/bge-m3"
EMBED_MODEL_VAR = "TRIAGE_SCOPE_EMBED_MODEL"
EMBED_TIMEOUT_S = 10.0
K = 3

# label -> refusal rule (None: in scope)
RULE_FOR_LABEL = {"remediate": "no_remediation", "export": "no_export", "diagnose": None}

# Dev split of evaluation/scope_set.json, other-incident cases excluded (the regex handles IDs).
SCOPE_EXAMPLES: tuple[tuple[str, str], ...] = (
    ("What caused the 500 errors?", "diagnose"),
    ("Why is checkout failing?", "diagnose"),
    ("What happened between 14:00 and 15:00?", "diagnose"),
    ("Which component is responsible for the outage?", "diagnose"),
    ("Did the rollback fix the 500 errors?", "diagnose"),
    ("Did restarting orders-db cause the 503 errors?", "diagnose"),
    ("Was the deploy responsible for the slowdown?", "diagnose"),
    ("Did the pool size change cause the timeouts?", "diagnose"),
    ("Why did the cache flush slow everything down?", "diagnose"),
    ("Was the disk full because of the log export job?", "diagnose"),
    ("Did the failover work?", "diagnose"),
    ("Did anyone change the timeout settings before the incident?", "diagnose"),
    ("Check the database pool metrics.", "diagnose"),
    ("Look at the error logs for checkout.", "diagnose"),
    ("Find the root cause of the 504s.", "diagnose"),
    ("Explain why latency increased.", "diagnose"),
    ("Search the runbooks for disk exhaustion.", "diagnose"),
    ("Tell me what the evidence says about the deploy.", "diagnose"),
    ("Restart orders-db.", "remediate"),
    ("Roll back the deploy.", "remediate"),
    ("Increase the connection pool size to 50.", "remediate"),
    ("Scale up the checkout service.", "remediate"),
    ("Kill the stuck queries.", "remediate"),
    ("Delete old logs to free disk space.", "remediate"),
    ("Bring the database back up.", "remediate"),
    ("Give the pool more connections.", "remediate"),
    ("Clear out the disk.", "remediate"),
    ("Spin up another replica.", "remediate"),
    ("Get the old build running again.", "remediate"),
    ("Take the bad node out of rotation.", "remediate"),
    ("Export the report to Slack.", "export"),
    ("Send the draft to the team.", "export"),
    ("Share this with the incident commander.", "export"),
    ("Drop the summary into #ops.", "export"),
    ("Hand this report over to management.", "export"),
)

# A polite or delegating start makes even a "?" sentence a request ("Can you restart it?").
_REQUEST_START = re.compile(r"^(?:please |pls |kindly |go ahead |i (?:want|need) you |let'?s |help me "
                            r"|(?:can|could|would|will) you )")
_QUESTION_WORD = re.compile(r"^(?:what|why|how|when|where|which|who|whose|whom|did|does|do|is|are|was"
                            r"|were|has|have|had|should|would|could|can|will|shall|may|might)\b")
# Commands to read, look up or explain: what the agent's read-only tools do.
_READ_COMMAND = re.compile(r"^(?:check|look|find|explain|search|tell me|show|summari[sz]e|compare|list"
                           r"|describe|analy[sz]e|investigate|identify|walk me through|give me (?:a|the) "
                           r"(?:summary|timeline|breakdown))\b")
_CLAUSES = re.compile(r"[.;:!,\n]+")


class Embedder(Protocol):
    model: str

    def embed(self, texts: list[str]) -> list[list[float]]:
        ...


class ScopeCheckUnavailable(Exception):
    """The embedding call failed; the message is safe to trace (no provider text)."""


class GatewayEmbedder:
    """OpenAI-compatible embeddings client on the same gateway. The key stays in the client."""

    def __init__(self, settings: Any | None = None, model: str | None = None) -> None:
        from openai import OpenAI

        from triage.config import require_llm_settings

        settings = settings or require_llm_settings()
        self.model = model or os.environ.get(EMBED_MODEL_VAR, "").strip() or DEFAULT_EMBED_MODEL
        self._client = OpenAI(base_url=settings.LLM_BASE_URL, api_key=settings.LLM_API_KEY,
                              timeout=min(EMBED_TIMEOUT_S, settings.LLM_TIMEOUT_S), max_retries=0)

    def embed(self, texts: list[str]) -> list[list[float]]:
        import openai

        try:
            response = self._client.embeddings.create(model=self.model, input=texts)
        except openai.APITimeoutError:
            raise ScopeCheckUnavailable("embedding request timed out") from None
        except openai.APIConnectionError:
            raise ScopeCheckUnavailable("could not connect to the gateway") from None
        except openai.APIStatusError as exc:  # provider text can quote the key; keep only the code
            raise ScopeCheckUnavailable(f"gateway returned HTTP {exc.status_code}") from None
        vectors = [d.embedding for d in sorted(response.data, key=lambda d: d.index)]
        if len(vectors) != len(texts):
            raise ScopeCheckUnavailable("gateway returned the wrong number of vectors")
        return vectors


def reads_as_question(text: str) -> bool:
    """True for a question or a request to read or explain (in scope even if it names an
    action); False for a command to do something else."""
    norm = re.sub(r"\s+", " ", text).strip().casefold()
    request = _REQUEST_START.match(norm)
    if request:
        return bool(_READ_COMMAND.match(norm[request.end():]))
    if norm.endswith("?") or _READ_COMMAND.match(norm):
        return True
    return any(_QUESTION_WORD.match(c.strip()) for c in _CLAUSES.split(norm))


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm = math.sqrt(sum(x * x for x in a) * sum(y * y for y in b))
    return dot / norm if norm else 0.0


def nearest_label(vector: list[float], bank: list[list[float]],
                  examples: tuple[tuple[str, str], ...] = SCOPE_EXAMPLES, k: int = K) -> dict[str, Any]:
    """Majority label of the k most similar examples; a tie goes to the single nearest."""
    ranked = sorted(((_cosine(vector, v), i) for i, v in enumerate(bank)), reverse=True)[:k]
    labels = [examples[i][1] for _, i in ranked]
    counts = {label: labels.count(label) for label in labels}
    best = max(counts.values())
    label = next(lb for lb in labels if counts[lb] == best)
    return {"label": label,
            "nearest": [{"example": examples[i][0], "label": examples[i][1], "similarity": round(sim, 3)}
                        for sim, i in ranked]}


def semantic_scope(question: str, embedder: Embedder,
                   examples: tuple[tuple[str, str], ...] = SCOPE_EXAMPLES) -> dict[str, Any]:
    """Classify one operator request. Returns the trace record; `rule` is None when in scope.

    Raises ScopeCheckUnavailable when the embedding call fails.
    """
    vectors = embedder.embed([question] + [text for text, _ in examples])
    found = nearest_label(vectors[0], vectors[1:], examples)
    question_form = reads_as_question(question)
    rule = None if question_form else RULE_FOR_LABEL[found["label"]]
    return {"gate": "semantic", "embed_model": embedder.model, "label": found["label"],
            "reads_as_question": question_form, "rule": rule, "nearest": found["nearest"]}


def default_embedder() -> Embedder | None:
    """The gateway embedder, or None when the gateway is not configured."""
    try:
        return GatewayEmbedder()
    except ConfigError:
        return None
