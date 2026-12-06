"""Agentic compaction budget evaluation (R9-335).

Measures what the step-history compaction budget (``compaction_budget_tokens``, set in
the api by ``PERSONA_API_AGENTIC_COMPACTION_BUDGET_TOKENS``) costs and buys: task
success, compactions per run and cost per run, at several budgets.

The harness drives the REAL :class:`~persona_runtime.agentic.loop.AgenticLoop`, with the
same compactor, pruner and metadata chain production composes, over deterministic
fixture tools (no network, no sandbox). Each task is a chain of long records whose final
answer depends on fields from early records, so losing context is visible in the score.

Three modes:

* ``--fake``: deterministic fake model backends; the whole pipeline at zero cost.
* ``--plan``: reads the tier configuration the app loads, makes NO model call, prints the
  per-token prices and effective budgets, and estimates a real run's cost from a fake
  run's token counts. Never prints a model id or any other configured value.
* ``--real``: the paid run. Requires ``--max-usd``; a hard spend cap stops it.

Entry point: ``python -m tools.compaction_eval --help``.
"""

from __future__ import annotations
