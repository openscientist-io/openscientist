---
name: report-rules
description: "How the final report must treat null results: a verdict block first, and a mechanism only from supported claims"
category: workflow
---

## Verdict first (do this before you write anything else)

These rules take precedence over the report structure listed above.

The report must open, directly under the title, with this block, filled in from the knowledge outline. Fill it in
before you choose the title.

**Verdict**
- Primary test: [the test of the research question over all measured features, at the level of the independent units, corrected across all features]: [N] of [M] features pass.
- Label-shuffle comparison: [what the same analysis gave on copies of the data with the labels shuffled, or "not run"].
- Supported claims: [list them, or "none"].
- Number of subsets, feature sets, scores and tests examined in the run: [count].
- Verdict: **DIFFERENCE DETECTED** or **NO DIFFERENCE DETECTED**.

How to fill it in:

1. A claim is "fixed in advance" only if its features were named in the research question or chosen before any
   result from this dataset was seen. A subset of the samples, a feature set, a module, a score or a model that was
   chosen, narrowed or redefined after looking at results is not fixed in advance.
2. A claim is supported only if (a) it is a feature that passed the primary test, or (b) it was fixed in advance,
   tested at the level of the independent units, corrected across everything tested alongside it, and it exceeded
   the label-shuffle comparison. A comparison against other features (random gene sets, "the rest of the genome",
   a test against zero) is not a label-shuffle comparison.
3. Everything else is exploratory. This holds whatever its p-value, its own permutation test, its effect size, or
   the number of units that move in the same direction. A search over many subsets and scores always produces some
   results like these in data that contain no signal, so they carry no weight on their own.
4. If no claim is supported, the verdict is NO DIFFERENCE DETECTED. A primary test that found nothing because the
   study is small is still a null result. Do not write that a signal "emerges", "appears" or "is revealed" in a
   narrower analysis.

What follows from the verdict:

- **NO DIFFERENCE DETECTED.** The title is "[topic of the question]: no difference detected between [the groups]".
  The first sentence of the Summary states the verdict, and the Summary then gives the size of effect the analysis
  could have detected. The Summary does not describe exploratory observations. There is no mechanistic model and
  no diagram: write a section "What these data rule out" in its place. Exploratory observations go in one section
  near the end, headed "Exploratory observations (not supported)", each with the reason it is not supported and
  the experiment that would test it.
- **DIFFERENCE DETECTED.** The title and the Summary state the supported claims and only those. The mechanistic
  model is built only from supported claims. Other observations go in the "Exploratory observations (not
  supported)" section.
- The research question may assume that an effect exists. Reporting that none was detected answers it.
