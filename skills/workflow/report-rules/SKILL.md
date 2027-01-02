---
name: report-rules
description: "How the final report must treat null results: a verdict block first, and a mechanism only from supported claims"
category: workflow
---

## Verdict first (do this before you write anything else)

These rules take precedence over the report structure listed above.

**If this run analysed no data** (no dataset was uploaded or obtained, and the work was literature and reasoning
only), leave the verdict block out, ignore the rest of these rules, and follow the report structure listed above.

**If the report structure above lists the items the question asks for**, open the report with those sections in
the order listed, and let the title name what they deliver. The section of an item marked as a test opens with the
verdict block below, filled in for that item alone, and what follows from its verdict holds inside that section,
never in the title. The section of any other item gives its answer with no verdict block. In every section, a
statistical claim is supported only as rule 2 below says, and any other is marked "Exploratory" where it appears.

Otherwise the report must open, directly under the title, with this block, filled in from the knowledge outline.
Fill it in before you choose the title.

**Verdict**
- Primary test: [the test of the research question over everything measured, at the level of the independent units, corrected across everything tested]: [the result, for example "N of M pass"], or "none possible" with the reason.
- Null comparison: [what the same analysis gave on data where the claim cannot be true: shuffled copies, a simulation with the effect set to zero, or a held-out part of the data], or "not run" with the reason.
- Supported claims: [list them, or "none"].
- Number of subsets, feature sets, scores and tests examined in the run: [count].
- Verdict: **SIGNAL DETECTED**, **NO SIGNAL DETECTED** or **NOT TESTED**.

How to fill it in:

1. A claim is "fixed in advance" only if the exact measurements it tests were named in the research question, or
   were recorded before any result from this dataset was seen. A topic named in the question (for example
   "lysosomal acidification") does not fix a set of measurements: a panel, module or score that you assemble for
   that topic is fixed in advance only if you recorded its members before looking at any result. A subset of the
   samples, a feature set, a module, a score or a model that was chosen, narrowed or redefined after looking at
   results is not fixed in advance.
2. A claim is supported only if (a) it passed the primary test, or (b) it was fixed in advance, tested at the level
   of the independent units, corrected together with every other fixed-in-advance claim tested in the run (all
   panels, modules and scores, not only the one it belongs to), and it exceeded its null comparison.
   A null comparison runs the same procedure on data in which the claim is false by construction: copies with the
   labels, outcome or order shuffled, a simulation with the effect set to zero, or data held out and not used to
   choose the claim. A comparison against other measurements (random gene sets, "the rest of the genome", a test
   against zero) does not break the relationship being claimed, so it is not a null comparison.
3. Everything else found in the data is exploratory. This holds whatever its p-value, its own permutation test, its
   effect size, or the number of units that move in the same direction. A search over many subsets and scores
   always produces some results like these in data that contain no signal, so they carry no weight on their own.
4. A statement that rests on published work and not on this run's data is "from the literature". Give its
   citation and say so. It is neither supported nor contradicted by these data, it does not change the verdict,
   and it is never presented as a finding of this analysis. An exploratory observation that agrees with published
   work stays exploratory: after a search, agreement with the literature is easy to find in data that contain no
   signal. Note the agreement and the citation next to the observation, as a reason to test it.
5. Choose the verdict:
   - **SIGNAL DETECTED** if at least one claim is supported.
   - **NO SIGNAL DETECTED** if a primary test or a null comparison was run at the level of the independent units
     and no claim is supported. A test that found nothing because the study is small is still a null result. Do
     not write that a signal "emerges", "appears" or "is revealed" in a narrower analysis.
   - **NOT TESTED** if there are fewer than two independent units per group or condition (for example every cell
     comes from one donor), whatever a test that treats repeated measurements as independent shows. Also if neither
     a corrected primary test nor any null comparison was possible (for example summary data only). Give the reason
     in the block.

What follows from the verdict:

- **NO SIGNAL DETECTED.** The title is "[topic of the question]: no [difference, association or effect, whichever
  the question asks about] detected". The first sentence of the Summary states the verdict, and the Summary then
  gives the size of effect the analysis could have detected. The Summary does not describe exploratory
  observations. There is no mechanistic model and no diagram: write a section "What these data rule out" in its
  place. Exploratory observations go in one section near the end, headed "Exploratory observations (not
  supported)", each with the reason it is not supported, any published work it agrees with, and the experiment
  that would test it.
- **SIGNAL DETECTED.** The title and the Summary state the supported claims and only those. The mechanistic model
  is built only from supported claims; statements from the literature may be used to interpret them, marked as
  such. Other observations go in the "Exploratory observations (not supported)" section.
- **NOT TESTED.** The title and the first sentence of the Summary say that the data did not allow a test, and why.
  Describe what was observed, with every observation marked "Exploratory: not tested against a null". An
  interpretation may be offered in a section headed "Hypotheses to test", not as a mechanistic model.
- The research question may assume that an effect exists. Reporting that none was detected answers it.
