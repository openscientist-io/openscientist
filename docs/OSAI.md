# Work with OSAI

OSAI plans research. You give it a goal, it searches the literature and drafts a research plan, and you edit the plan and launch its runs. Each run is an ordinary OpenScientist discovery job with a role.

This page describes what the code in this repository does. The sections on limits and endpoints name the code they come from.

## What it does

1. On the New page, choose **Work with OSAI**, write your goal and optionally upload data files, then choose **Start OSAI**. The goal can be a question, a prompt or a research interest, at least 10 characters.
2. OSAI runs as a plan job with one iteration. It searches PubMed, then submits a research plan. The plan job has no chat.
3. When the plan job has completed, its **Research plan** tab shows the plan. You edit it, save it and launch its runs.
4. Each run is a discovery job. Its page shows its role in the plan and links back to the plan if you can open it.

OSAI runs on the agent harness the configured provider selects: Claude Code, Codex or omp. All three get the planner's system prompt, the plan tool and no skills, and the planner tests run on each. With Codex, the plan job waits for the tools server to connect before OSAI's first turn, since Codex offers a model only the tools that are connected when it builds a request.

OSAI's proposal is kept as it was submitted. You can drop your edits with **Reset to OSAI's proposal**, unless that would remove a launched run or change its analysis plan.

### Switching OSAI on and off

OSAI is off until an administrator switches on **Research planning with OSAI** in the admin settings (`admin_settings.osai_enabled`, off by default). While it is off, the New page does not offer **Work with OSAI**, and no plan starts, from the page or the REST API. A plan that was waiting in the queue when OSAI was switched off ends cancelled when its turn comes, with the reason "An administrator switched research planning off.", and the queue moves on. Existing plans stay readable and editable, and their runs still launch.

## The plan form

The owner of a completed plan job can edit these fields.

Plan:

- **Plan title**: 3 to 100 characters. It also becomes the plan job's title.
- **Research question**: the goal restated as a question a study can answer, 10 to 4000 characters.
- **Approach**: how the runs together answer the question.
- **Background**: what the literature search found, with PMIDs.
- **Working hypotheses**, **Success criteria**, **Limitations**, **Open questions to settle before launching**: one item per line, up to 12 items of 300 characters each.
- References are shown, not edited. A reference is marked "not retrieved by OSAI" when it has no PMID, or when the plan job that submitted the plan did not retrieve that PMID with its PubMed search. The plan tool sets the mark when OSAI submits the plan, and a save takes it from OSAI's proposal, so neither the plan form nor the REST API can set or clear it. The mark rests on what the plan job recorded, so it is a hint and not a proof.

Each run:

- **Title**: 3 to 100 characters.
- **Agent**: the profile that gives the run its role. See the agent profiles below.
- **Research question**: 10 to 4000 characters. The run works on this question.
- **What the run hands over**: what the run must deliver when it ends.
- **Analysis plan**: what a run that analyses data commits to before it sees a result. It has five optional fields of up to 600 characters each: **Primary outcome**, **Comparison**, **Planned test**, **Controls** and **Minimum effect or power**. The section starts collapsed. Once the run has been launched, its analysis plan can no longer be changed: the fields are disabled, and a save that changes them is refused. A save is compared with the analysis plan in the latest job of the run, whatever was saved or reset in between.
- **Skills**: skills the run starts with, from the skills enabled in the deployment. Workflow skills are not listed because every run follows them.
- **Tools**: the optional tools the run starts with. A new run starts with its agent's tools. An empty choice gives the run none of the optional tools, only its harness's own file and shell tools. The tools are `execute_code`, `search_pubmed` and `read_document`, and three Phenix tools where Phenix is installed.
- **MCP servers**: the servers the run may call. A deployment offers only the built-in `openscientist-tools` server.
- **Builds on**: the runs whose reports this run reads. See "What a run that builds on others receives" below.
- **Iterations**: from 1 up to the cap an administrator set for jobs. A new run starts at 5, or at the cap if that is lower.
- **Hypotheses**: whether the run keeps hypotheses. Unset takes the agent's default.
- **Uploaded data**: whether the run gets the files uploaded with the goal. Unset gives them to an agent that needs them.
- **Autonomous** or **Coinvestigate**: the investigation mode of the job.

You can also add a run, with **Add run**, an agent, a title and a question, and remove a run that was never launched. A launched run stays in the plan.

Above the run cards, a graph shows the runs as boxes, with an arrow from each run to the runs that build on it. A box has the colour of the status of the run's latest job, and is light grey for a run that was never launched. Below the graph, a summary line counts the runs that are finished, under way, ready, waiting, blocked and failed, leaving out the counts that are zero.

**Save plan** checks the plan against what the deployment offers now. It refuses unknown agents, skills, tools or servers, repeated run keys, iterations above the cap, dependency cycles and agents that cannot work without data or without earlier reports, and it lists each problem. It also refuses to remove a launched run or to change its analysis plan. The plan is saved against the version you loaded, so a save fails if the plan changed since.

## Launching runs

Runs launch only from your saved version of the plan, once the plan job has completed. OSAI's unsaved proposal cannot be launched. **Launch** on a run's card and **Launch all ready runs** each save the plan first, and launch the version just saved. If another edit is saved before launch, reload the page and review the updated plan before trying again.

- A run that builds on nothing is ready at once.
- A run that builds on other runs waits for them. Its card says "Waits for" and names them, and **Launch** is disabled until each one has a completed job.
- A run is blocked when a run it builds on failed or was cancelled and has no completed job. Its card says "Blocked", names that run and how it ended, and asks you to run it again. **Launch** stays disabled until you do.
- **Launch all ready runs** starts every run that was never launched and whose dependencies have finished. It leaves launched runs alone and reports the runs it could not start, with the reason.
- A run whose job waits for your feedback, as runs the planner set to coinvestigate do after each iteration, shows "Waiting for your feedback" in bold and a **Give feedback** button that opens that job, where you answer. It stays counted as under way, and cannot be launched again.
- A run that finished, failed or was cancelled shows **Run again**. A run with a job under way cannot be launched again. While a run is being run again, the runs that build on it wait for the new job.
- Nothing launches on its own: you start each run, with **Launch** or **Launch all ready runs**.
- The page polls the jobs, so run cards, the graph and the summary line follow the jobs' status.

Beside the buttons, a line says what is still to launch: "N runs to launch, M iterations in all", counting the runs that were never launched.

### What a run that builds on others receives

When a run launches, its job directory gets an `inputs/` directory with, for each run it builds on:

- `<run key>-report.md`: that run's `final_report.md`. A report that is missing or larger than 5 MiB refuses the launch.
- `<run key>--<file>`: the regular files that run left directly in its `outputs/` directory.

A run's key is lowercase words joined by single hyphens, so two runs never produce the same file name. The run's prompt also quotes the start of each run's answer, up to 1500 characters, and the full answer is in the report. Each report is identified by the source job's title at launch and the question that job actually ran. Later edits to the plan do not change that attribution. The runs it builds on must be completed jobs of the same owner under the same plan.

Every run's prompt also carries its role, what it must hand over, its analysis plan, the plan's working hypotheses, success criteria and limitations, and the titles of the plan's other runs. A run with an analysis plan is told to follow it and to report every deviation. A run of a plan with working hypotheses or success criteria is asked to say in its report which of them its results bear on and how.

The role's name and instructions are copied into the run's job when it is launched, so every iteration of that job keeps them, also after an upgrade that changes the profile.

Hand-off files are capped. See the limits below.

## Combining finished runs

**Combine finished runs** adds a run that reads the reports of the runs you choose and answers one question from them. It needs at least two finished runs, and you can choose two to eight. The agent is one of the profiles that read the reports of earlier runs: the Critic, the Reproducibility auditor, the Synthesizer or the Report writer. **Add the run** adds it to the form for you to save and launch later. **Add and launch** adds it, saves the plan and launches it.

Finished runs are this plan's runs that have a completed job.

## Who can see a plan

- The owner can read, edit, save and launch.
- Users the plan job is shared with can read the plan: its text, references, graph and runs, with each run's analysis plan. They cannot save or launch.
- Sharing the plan job does not share its runs. A share sees the status of a run only if that run's job is itself shared with them or public. Every other run looks never launched to them: its box in the graph is light grey, and the REST API gives it the state "Ready to launch" with no jobs. Share the run jobs as well to let someone follow progress.
- A reader who sees the job only because it is public does not see the plan. They see the plan job's Research Log, whose entry for the submitted plan holds only the number of runs.

The plan's title becomes the job's title, which every reader of the job sees. A run's role, plan title and inputs show only to viewers with direct access to the run, and its link to the plan only when the viewer can open the plan. The `inputs/` directory is not served to a public-only reader of a run. `docs/SECURITY_REVIEW.md` has the details.

## What it costs

Every run is a job under the usual budgets and limits. A launch is refused with the budget message if the job would exceed a budget or the iteration cap. The plan job is a job too, with one iteration. Runs that build on others do not share a budget. Each counts on its own. Viewers who may not see costs do not see the amounts in a refusal.

Starting a plan or a run needs the permission to start jobs, as creating any job does.

## Agent profiles

Every run is the discovery agent with a narrower job. A profile adds instructions to every prompt of the run and sets the tools the run starts with. You can change the tools of a run, not its instructions. The profiles are built in: a plan's catalog records them when the plan job starts, and a run's job records its own when it is launched.

| Key | Name | What it does | Needs |
| --- | --- | --- | --- |
| `generalist` | Discovery scientist | The standard OpenScientist loop: explores the data, reads the literature, forms hypotheses and tests them. | |
| `literature-scout` | Literature scout | Maps what is published on one question: what is established, contested or unmeasured, each claim with its PMID and quote. | |
| `meta-analyst` | Meta-analyst | Reviews the published studies on one question by a protocol fixed before the search and, where they allow it, pools their effects, with heterogeneity, bias and certainty. | |
| `data-curator` | Data curator (Data2Agent method) | Makes the uploaded dataset ready for analysis: inventory, data dictionary, quality and FAIR checks, and what the data does and does not state. Tests no hypothesis. | Uploaded data |
| `data-analyst` | Data analyst | Analyses the uploaded data for one question, with effect sizes, intervals and a figure for every quantitative result. | Uploaded data |
| `omics-analyst` | Omics analyst | Analyses uploaded omics data: quality control, normalisation, batch effects, differential analysis with FDR control, and enrichment against a stated background. | Uploaded data |
| `statistician` | Statistician | Tests stated hypotheses rigorously, with assumptions checked, multiplicity controlled and null results reported. Keeps hypotheses. | Uploaded data |
| `hypothesis-generator` | Hypothesis generator | Turns literature and a first look at the data into ranked, testable mechanistic hypotheses. Keeps hypotheses. | |
| `methods-designer` | Methods designer | Designs the study that would answer the question and hands it over as a protocol: design, controls, randomisation, blinding and a sample-size calculation. Runs no experiment. | |
| `critic` | Critic | Reviews the reports of earlier runs as a referee would and lists what must be redone. | Earlier runs |
| `reproducibility-auditor` | Reproducibility auditor | Re-runs the code and files that earlier runs handed over and compares every number with the one reported. Give it the uploaded data when those runs used it. | Earlier runs |
| `synthesizer` | Synthesizer | Combines the reports of earlier runs into one answer: agreement, conflicts, confidence and next steps. | Earlier runs |
| `report-writer` | Report writer | Writes the reports of earlier runs up as manuscript-style methods and results, with figures and tables made from the handed-over files. | Earlier runs |

An agent that needs uploaded data cannot be chosen when no file was uploaded with the goal. An agent that needs earlier runs must build on at least one.

## Limits

| Limit | Value | Where |
| --- | --- | --- |
| Runs in a plan | 8 (`MAX_RUNS`) | `osai/plan.py` |
| Size of a plan as stored | 256 KiB (`MAX_PLAN_BYTES`). A save lists a larger plan as a problem. | `osai/plan.py` |
| Runs one run builds on | 8 (`MAX_DEPENDENCIES`) | `osai/plan.py` |
| Each field of a run's analysis plan | 600 characters | `osai/plan.py` |
| Hand-off files per run built on | 10 (`MAX_HANDOFF_FILES`), taken from `outputs/` in directory order | `osai/plan.py` |
| Size of one hand-off file | 20 MiB (`MAX_HANDOFF_FILE_BYTES`) | `osai/plan.py` |
| Hand-off bytes in one launch, over all runs it builds on | 100 MiB (`MAX_HANDOFF_BYTES`) | `osai/launch.py` |
| Size of one report | 5 MiB (`MAX_REPORT_BYTES`) | `osai/launch.py` |
| Hand-off file names | letters, digits, `.`, `_` and `-`, up to 100 characters, starting with a letter or digit. Other files are skipped. | `osai/launch.py` |
| Iterations of a run | the administrator's cap | admin settings |
| References, hypotheses, criteria, limitations, open questions | 40, 12, 12, 12, 12 | `osai/plan.py` |
| One hypothesis, criterion, limitation or open question | 300 characters | `osai/plan.py` |

## REST API

The endpoints are under `/api/v1/plans` and use the same authentication as the rest of the API. Reading needs access to the plan. Changing needs the owner. Starting needs the permission to start jobs.

| Method and path | What it does |
| --- | --- |
| `POST /plans` | Start OSAI on a goal. JSON body, or multipart with optional `data_files`. Answers with the plan job. Answers 413 for files over the size limit or too many files, 400 for a file that is refused, and 409 while an administrator has switched OSAI off. |
| `GET /plans/{job_id}` | The plan: OSAI's proposal, the owner's saved version, its `version`, the catalog summary, and each run's state with the jobs the caller can read. Owner and shares only. A reader of a public job gets 404. |
| `PUT /plans/{job_id}` | Save the owner's version, or with `plan: null` go back to OSAI's proposal. The body names the `version` loaded. Answers 409 if the plan changed since, and 422 with the problems to fix, which include removing a launched run or changing its analysis plan. |
| `POST /plans/{job_id}/runs/{run_key}/launch` | Launch one run of the saved plan. Answers with the run's job. Answers 409 if the run is under way or waits for the runs it builds on. |
| `POST /plans/{job_id}/launch-ready` | Launch every ready run. Answers with the jobs started and the reason for each run refused. |

Unlike the page's buttons, the launch endpoints do not save the plan first: save it with `PUT`.
