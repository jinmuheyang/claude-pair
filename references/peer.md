# Blind Peer Collaboration

Branch delta for equal-footing second-model collaboration: joint architectural design, doc/spec/rule co-review, and open-ended trade-offs. Uses `claude_run.py` as a freeform Markdown transport in a **fresh session** (`start`).

## 1. Blind First Pass (Setup, Prompt & Dispatch Delta)

Work **blind** on the first pass so neither model anchors the other:

1. **Record the host agent's independent position**: write the host's own brief initial assessment to the host scratch directory (e.g., `<scratch>/<task>_host_draft.md`) before reading Claude's reply.
2. **Write the blind prompt**: give Claude only the user's raw goal, context, stated constraints, **sparse pointers** to every file in scope (exact absolute paths when files span directories), and an explicit invitation to analyze independently, challenge premises, surface blind spots, and name concrete trade-offs — keeping the host's draft conclusions strictly out of the prompt.
3. **Dispatch flags**: add `--mode read-only` to `claude_run.py start` for freeform Markdown output (omit `--receipt`). Keep default session persistence so cross-examination `resume` remains available; add `--ephemeral` only for quick one-shot queries that will need no follow-up.

**Done when** the host's independent draft is saved in scratch, the Claude prompt conveys full problem context and **sparse pointers** with zero draft conclusions, and the run launches via `start --mode read-only`.

## 2. Optional Cross-Examination (1 Round Max)

Compare Claude's independent reply against `<task>_host_draft.md`:

- **Aligned or complementary**: proceed directly to Step 3 synthesis.
- **Substantive disagreement or tension**: run **at most one** `resume` turn on the same `session_id` sharing the host's contrasting position and rationale; ask Claude to steelman/rebut with concrete evidence, explicitly state **which new evidence changed its judgment and which did not (with rationale)**, and revise only where evidence outweighs its view.
- **New option surfaced in round 2**: keep the 1-round cap — surface the newly proposed option and open questions in Step 3 so the user decides whether to run an extra round.

**Done when** alignment is confirmed or the single cross-examination round completes.

## 3. Fact-Check & Dual-Perspective Synthesis (Steps 4–5)

1. Verify concrete file, line, config, version, or environment claims — including **shared factual premises** both models converged on — against actual sources; drop or correct ungrounded claims, state the verification basis for environment/version-dependent conclusions, and mark unverified external/runtime claims explicitly as uncertain.
2. In Step 5's **outcome-only reply**, structure the synthesis as:
   - **Consensus**: points both models independently converged on (with verification basis where grounded in facts/environment).
   - **Divergences & trade-offs**: genuine disagreements preserved intact with each side's rationale.
   - **Recommendation & decisions**: concrete next options (including any new round-2 option or decision on running an extra round) requiring the user's call.

**Done when** factual premises (both divergent and shared) are verified or explicitly marked uncertain, any substantive divergence was tested (at most 1 `resume` round) and preserved transparently, and the **outcome-only reply** presents clear options for the user.
