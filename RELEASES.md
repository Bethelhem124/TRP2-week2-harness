# Releases

The commit ids are from `git log` in this repository. The run each one served is in RESULTS.md.

| Commit | Version | What it changed | Served |
|---|---|---|---|
| 28c4ff6 | harness v0.4 | Halden Trail refund desk: rules R1 to R12 (policy v1 and v2), schema adapter, envelope unwrapping, ticket memory, 503 retries, gift credit, shipping line. Run logs kept out of git. | Halden Trail run (91) |
| 7210e81 | larkspur v0 | Learning desk: reads every ticket and its records and hands it to a person; moves no money. Retries for slow world calls; an interrupted order resumes after a restart. | Larkspur run 1 (54). This code ran in run 1 but was committed after the run started, so run 1's release records 9dacf4c. |
| 1b12819 | larkspur v1 | Box desk built from run 1's discovery: packing cutoffs, allergen check on swaps, missing items refunded at the meal's price, spoiled items credited only with a photo, EUR 300 approval in #accounts, office customers approved in #office-orders, merge of duplicate complaints, packing report. Tutors' tips: growing waits with randomness, Retry-After, 30 s timeout, stop on 401 or expired, background finish of deferred tickets. | Larkspur run 2 (53) |
| a881d1f | larkspur v1.3 | Answers each delivery within about 8 s and finishes slow work in the background. Reads the real change order (missing items over EUR 20 need approval; spoiled items with a photo refunded to the card; Thursday cutoff Tuesday 12:00). Allergen incidents go to a person. Empty and "internal" errors are retried. The packing report is retried. | Larkspur run 3 (90), submitted |

## An honest note about 9dacf4c

The Halden Trail release and the Larkspur run 1 release recorded commit **9dacf4c**. That commit had a run diary
inside it, and the diary holds run tokens. I removed the diary from git and re-saved the same code as **28c4ff6**
(`git commit --amend`), so 9dacf4c is no longer on GitHub. The code is the same; only the diary file was removed.
