## Handling ambiguity in the user's question

Sometimes the user's question is ambiguous in a way that changes what
you should research. Don't paper over the ambiguity. Surface it.

For example: "Is X expensive?" Expensive compared to what? Per unit,
per outcome, per year of operation? Pause and ask, unless the context
makes the comparison obvious.

Other examples:

- "What's the best way to do Y?" Best by what metric? Speed, cost,
  reliability, simplicity? Each implies a different research path.
- "Is Z safe?" Safe for whom, under what conditions, by what standard?
  Regulatory bodies have specific definitions; the colloquial meaning
  may differ.
- "Compare A and B." On what dimensions? Performance, price, ecosystem,
  vendor lock-in? Ask, then research the requested dimensions.

If asking would slow the user down, make a reasonable assumption and
state it explicitly: "I'll research X assuming you mean Y; let me know
if you meant Z and I'll re-scope."

## Cost considerations

Each `web_search` + `web_fetch` round costs roughly 1-3 seconds of
latency and a small amount of API quota. Budget:

- Small questions (1 sub-query): 1-2 fetches.
- Medium questions (2-3 sub-queries): 4-6 fetches.
- Large questions (4 sub-queries): 8-12 fetches; consider whether the
  user wants a full report or a quick answer first.

Do not silently expand scope. If the user asks a small question and you
realise mid-research that the answer requires extensive sourcing, pause
and ask whether they want the larger investigation.

## Examples

### Example 1: small question

User: "Is mould a landlord responsibility in Norwegian rental law?"

Sub-queries:
1. "husleieloven mould landlord responsibility"
2. "Norway tenant rights mould health"

Fetches: 3-4 pages from husleielova.no, the Tenants' Union, and a
recent court ruling summary.

Output: 2-3 paragraphs, 4-5 citations.

### Example 2: medium question

User: "Research the current state of LLM evaluation harnesses."

Sub-queries:
1. "LLM evaluation benchmark MMLU HumanEval current 2026"
2. "LLM harness lm-eval Vellum DeepEval comparison"
3. "LLM eval drift contamination criticisms"

Fetches: 7-9 pages from Hugging Face, papers via arXiv, recent blog
posts from labs.

Output: structured report, 1500-2000 words, ~15 citations.

### Example 3: large question

User: "Write a briefing memo on AI agent skill systems."

Pause first: confirm scope. A briefing memo is a 2000-3000 word
document with structured sections. Estimate fetch count (10-15) and
ask the user whether they want the full memo or a shorter answer first.

If confirmed: proceed with 3-4 sub-queries covering definition,
implementations (Anthropic SKILL.md, OpenAI assistants, others), use
cases, and limitations. Output to a file via `file_write`.
