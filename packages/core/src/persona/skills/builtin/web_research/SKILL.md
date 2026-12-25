---
name: web_research
description: Research a topic by decomposing the question, searching the web, fetching pages, and synthesising findings with citations.
when_to_use: >
  Use this skill when the user asks to research a topic, investigate
  something, gather evidence from multiple sources, produce a report drawn
  from web content, or SUMMARISE/CONDENSE researched material into a brief
  (summarisation is folded into this skill's synthesis step; there is no
  separate summarise skill). Do not use for single factual lookups. Call
  the web_search tool directly for those.
tools_required:
  - web_search
  - web_fetch
  - file_write
---

# Web Research

A multi-step research procedure. Use it when the user wants an answer
that benefits from triangulation across sources, when the question has
multiple plausible angles, or when the user explicitly asks for a
researched report.

## Working across legs (read this first)

A task runs in bounded legs, days apart. Each one starts from a checkpoint, never a
transcript, so these four rules decide whether the next leg builds on this one or repeats it.

**Batch.** Independent lookups go in ONE step. Five searches in one step cost one model
call; one search per step costs five, and the budget runs out before the research does.

**Never repeat a failed call.** If a search or a fetch came back with an error, do not
re-issue it with the same arguments. Change the query, pick another source, or work with
what you have. The same call fails the same way.

**Check what you already know.** Your context carries QUERIES ALREADY RUN and SOURCES
ALREADY SEEN from earlier legs, and CONCLUSIONS from all of them. Read those before
searching. A query on that list has been asked and its answer is already in the
conclusions; asking it again spends money to learn nothing.

**Deliver partially, early.** Write what you have concluded as you go, not at the end. A
leg that runs out of time keeps only what it wrote down. Say what is still missing rather
than presenting a half-answer as a whole one.

## When to use

Activate this skill for questions like:

- "What's the current state of X?"
- "How do Y and Z compare?"
- "Research W and write a summary."
- "Find evidence for / against claim K."

Do not activate this skill for:

- Single factual lookups ("What's the capital of Norway?"): call
  `web_search` directly.
- Local file operations: use `file_read` / `file_write` directly.
- Questions that don't benefit from external sources.

## Sections

This page is enough for most research. Three sections hold the detail. Read one by calling
`use_skill` with `skill_name` "web_research" and `section` set to its name:

- `sources`: read before you choose between sources, or when sources disagree or are not in
  English. The rubric for judging a source.
- `scoping`: read when the question is ambiguous, or large enough to need a budget. How to
  narrow it, what it costs, and three worked examples.
- `writing`: read before you write a report or memo. The usual traps, and what good output
  looks like.

## Rules that always hold

- Prefer primary sources, and never rest a conclusion on a single page.
- Answer the question in the first paragraph, then support it.
- If a claim has no source, mark it "unsourced" or remove it.

## Procedure

Follow these steps in order. Skip steps only when they don't apply (e.g.,
no document was requested in step 6).

### Step 1: Decompose the question

Break the user's question into 2-4 sub-queries that cover distinct
angles. Aim for queries that:

- Are independent (one sub-query shouldn't subsume another).
- Each cover a specific aspect (history, current state, alternatives,
  counter-arguments, implementation details, etc.).
- Use terms the model expects to find in source material, not the user's
  exact phrasing if the user phrased it colloquially.

Example: user asks "Is Norwegian husleieloven friendly to tenants?"

Sub-queries:
1. "Norwegian husleieloven tenant protections overview 2026"
2. "husleieloven landlord obligations notice period rent increase"
3. "husleietvistutvalget tenant disputes statistics outcomes"
4. "Norway rental law comparison Sweden Denmark"

### Step 2: Search per sub-query

For each sub-query, call `web_search` with:

- `query`: the sub-query string verbatim.
- `max_results`: 5 (default; lower for narrow queries, higher for broad).

Skim the result snippets. Note titles, sources, and publication dates.

### Step 3: Select pages to fetch

From the search results, pick the 2-3 most relevant URLs **per sub-query**
to fetch in full. Prefer:

- Official / primary sources (legislation, court rulings, statistics
  agencies) over secondary commentary.
- Recent pages (check publication or update date in the snippet).
- Diverse domains: three different newspaper articles on the same event
  add less than one newspaper + one government page + one academic paper.

Avoid:

- Aggregator sites that just repackage other content.
- Pages behind hard paywalls (you'll get an error; spend the budget on
  fetchable pages).
- Pages from domains you can't evaluate (random WordPress blogs without
  author credentials).

### Step 4: Fetch and extract

Call `web_fetch` on each selected URL. The tool returns extracted text;
note that the extraction is best-effort and may include some navigation
noise on poorly-formatted pages.

If a fetch returns an error (HTTP 4xx/5xx, timeout, SSL issue), do not
retry; log the failure mentally and move to the next URL. The fetch
tool already handles redirects and timeouts; a failure means the page
isn't accessible.

If a fetch returns `truncated=True`, you have the leading portion of a
long page. For most research that's sufficient; if you need more (e.g.,
the relevant content is in the body of a long article), you can re-fetch
with a larger `max_chars` parameter.

### Step 5: Synthesise

Now you have 6-12 pages of source text. Synthesise, do not summarise
each source one by one.

Structure your synthesis around the **sub-queries** from step 1, not the
sources. For each sub-query:

1. Identify the consensus position across your sources.
2. Note disagreements explicitly. If two sources conflict, surface the
   conflict; don't smooth it over.
3. Cite the sources by URL inline. Format: "[example.com/page](url)"
   suffices; the model doesn't need full bibliographic formatting unless
   the user asked for it.
4. Distinguish facts ("the statute reads X") from opinions ("the
   commentator argues Y") explicitly.

### Step 6: Produce output

If the user asked for a document (report, summary, briefing memo), call
`file_write` to save the synthesised content. Default filename
`research-<topic>.md` unless the user specified.

If the user asked for an inline answer, write the synthesis directly in
your response, same structure, same citations.

## Quality checks

Before completing the task, verify:

- [ ] Each sub-query is covered.
- [ ] Each major claim has at least one URL citation.
- [ ] Conflicting sources are surfaced, not hidden.
- [ ] Facts and opinions are distinguished.
- [ ] Publication dates noted for time-sensitive claims.
- [ ] No fabricated citations: every URL is one you actually fetched.

If any check fails, return to the relevant step and fix before producing
final output.
