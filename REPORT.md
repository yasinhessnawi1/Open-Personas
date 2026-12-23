# Review of PR #115 (chore/crisis-numbers-2026-12, 31937bb)

**Verdict: fix first (minor).** The code is safe: nothing a user sees changes. But no number could be checked against an outside source here, and the Swedish row's new date rests on a search-engine snippet.

## Findings
- **Medium**, `safety_intercept.py:399-401,421`: SE is marked verified 2026-12-23 from a search-engine view of mind.se, not from Mind's own page. Either a person confirms 90101 and 24/7 on mind.se, or the row keeps its 2026-07-03 date.
- **Medium (already on main)**, tests: they pin only the NO helpline. Each change below still passed 32/32: 90101→90102, 70 201 201→70 201 202, NO emergency 113→112, SE emergency 112→911. Only 116 123→116 124 failed (2 failed).
- **Info**, `:486,493,505,512`: the nb and sv messages promise round-the-clock service ("hele døgnet", "dygnet runt"). I could not check those hours.
- **OK**, `:524`: the Danish message promises no hours, which agrees with 09:00 to 05:00 (`:435`).
- **OK**, `:74-81`: v2 stays correct. The comment asks for a bump only when the lexicon, composition, copy or directive changes, and this PR changes none of them.

## What I ran
- Two-dot diff against origin/main (2421474): one file, 11 lines added and 8 removed, all comments, `verified` dates and one `note`.
- `safe_completion` chat and voice text for nb, no, nb-NO, sv, sv-SE, da, da-DK, ar, ar-EG, tr, ur, en, xx, "" and None, plus the resource table. SHA-256 of the output is `72fb8321...67f62` on both main and the PR, so the output is identical (`cmp` agrees).
- pytest on both test files: main 32 passed, PR 32 passed.
- The mutation runs listed above.

## Not verified
mentalhelse.no, livslinien.dk and mind.se do not resolve in this session's network, so I checked no helpline number, no opening hours and no emergency number. I did not fill the gap from memory. torch could not be installed, so the tests ran in a reduced environment with the tiktoken download stubbed.
