---
name: null-first
description: Before reporting any pattern, show that the same analysis does not produce it from data where the pattern cannot exist
category: workflow
---

# Null First: Signal or Noise

## When to Use This Skill

- In iteration 1 of every job, whatever the data type or question
- Before recording any finding that claims a pattern: a difference, an association, a trend, a cluster,
  a predictor, an enrichment, a fit
- Before writing the final report

## The principle

Any flexible analysis finds patterns in pure noise. A p-value, an effect size, a good-looking figure and
agreement with the literature do not tell you whether you are looking at signal, because noise produces all
four once you have searched for a while.

**A pattern counts as signal only if the same procedure, run on data in which the pattern cannot exist, does
not produce it.**

The research question may assume that an effect exists ("investigate how X changes"). Do not adopt that
assumption. "No signal was detected in these data" is a complete and correct answer whenever the checks below
do not pass.

## Step 1: State the claim and what would break it

For each pattern you intend to claim, write down:

1. **The relationship**: what is related to what (an outcome, label, time, exposure or structure, and the
   measurements).
2. **The independent units**: the things that were sampled independently (patients, donors, animals,
   experiments, sites). Repeated measurements within a unit (cells, voxels, time points, technical
   replicates) are not independent and do not count toward the sample size.

## Step 2: Build null data from the real data

Make copies of the dataset in which the relationship under test is destroyed and everything else is kept:
the same values, the same missingness, the same correlations among measurements, the same grouping of
measurements within units. Choose the scrambling that fits the claim. Examples:

| Claim | A null that destroys only that relationship |
|---|---|
| Groups differ | Shuffle the group labels across independent units (within each unit, if units contain both groups) |
| A measurement is associated with, or predicts, an outcome | Shuffle the outcome across independent units |
| A model predicts held-out data | Refit the whole model on a shuffled outcome and score it the same way |
| A trend or order over time or dose | Shuffle or block-shift the time or dose order |
| A gene set, pathway or feature group is special | Draw random sets matched in size and basic properties |
| The data contain clusters or structure | Shuffle each measurement independently across units |
| No shuffle is possible | Simulate from a fitted model with the effect set to zero, or split the data and confirm in the held-out half |

These are examples, not a menu. For any other design, ask: "what is the smallest change to this dataset that
makes my claim false by construction?" and make that change.

## Step 3: Run the whole procedure on the null data

1. Run **everything that led to the claim** on at least 20 null copies (more when it is fast): the
   filtering, the choice of subset, the choice of features or sets, the model selection, the scoring. If you
   chose something after looking at the real data, the null run must be allowed to make its own choice the
   same way.
   If the design allows fewer than 20 distinct null copies (for example 3 units per group), use every distinct
   one and state how many there were and the smallest p-value they could give.
   If this is too slow for 20 copies, use as many as time allows and say how many, or confirm the claim in a
   held-out part of the data.
2. Compare the real result with the null results, using the quantity you would report: the number of
   features passing, the best statistic, the model's accuracy, the strength of the cluster or trend.
3. The real data show signal only if the real result clearly exceeds the null results. Report the
   comparison in numbers (for example "real: 412 features pass; null copies: 0 to 3").

Searching is itself part of the procedure. If you tried many subsets, scores or models before one worked,
the null copies must go through the same search. A search that finds something equally strong in the null
copies has found noise.

## Step 4: Check that the procedure can find a real effect

When it is feasible, add a known effect of realistic size to a null copy and confirm that the procedure
recovers it. This tells the reader how to read a negative result: "no signal detected, and an effect of
size S would have been detected" is far stronger than "no signal detected".

## Step 5: If the real data do not beat the null

- The answer to that question is **"no signal detected"**. State it as the main result, with the size of
  effect the analysis could have detected.
- Do not keep searching until something passes. You may explore, but label everything found after a failed
  null comparison as **exploratory**, and do not build a mechanism, model or recommendation on it.

## Step 6: Reporting

- The summary opens with the null comparison in numbers, for the main claim.
- Mark every claim **Supported** (it beat its null, at the level of the independent units) or
  **Exploratory** (it was not tested against a null, or did not beat it).
- If no claim is supported, the title and summary say that no signal was detected. Do not name a mechanism
  or a "selective" or "specific" effect.
- Never leave a null comparison, or a corrected analysis that found nothing, out of the final report.
