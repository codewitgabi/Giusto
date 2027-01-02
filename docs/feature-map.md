# Giusto feature map

Everything to build, from first commit to the last planned release.

**Where things live**

| Part | Repo | Contents |
| --- | --- | --- |
| [1. Backend](#1-backend) | This one | API, trace intake, workers, scorers, database |
| [2. SDKs](#2-sdks) | This one | Python, then TypeScript |
| [3. Command line and CI](#3-command-line-and-ci) | This one | CLI, GitHub Action |
| [4. Web app](#4-web-app) | Separate repo | Next.js app that talks only to the API |
| [5. Delivery](#5-delivery) | Mostly this one | Deployment, tests, docs, demo |

**Phases**

| Tag | Meaning |
| --- | --- |
| `Alpha` | Public alpha, day 7 (Jan 10) |
| `Launch` | Public launch, day 14 (Jan 17) |
| `R1` | Agents and custom code |
| `R2` | Improvement |
| `R3` | Production |
| `R4` | Security and benchmarks |
| `Later` | In scope, but not assigned to a release; ordered by user requests |

Items marked † were added to the original scope. They are needed to make a stated feature work, or their phase is a proposal.

---

## 1. Backend

Python, FastAPI, PostgreSQL, Redis.

### B1. Foundation

- [x] **B1.1 Service skeleton** `Alpha`: API and worker processes sharing one codebase, with settings, structured logs, and health checks.
- [x] **B1.2 Database and migrations** `Alpha`: PostgreSQL schema for the main records, with immutability enforced for dataset, prompt, and scorer versions.
- [x] **B1.3 Job queue** `Alpha`: Redis-backed queue shared by runs and, later, traces. A stopped worker loses and duplicates nothing.
- [x] **B1.4 API contract** `Alpha` †: versioned REST API with a published OpenAPI file. The web repo generates its client from it.
- [x] **B1.5 Live progress stream** `Alpha`: pushes run progress to the web app and CLI.

### B2. Access and security

- [x] **B2.1 Sign-in** `Alpha`: accounts and sessions that work for a web app hosted separately.
- [x] **B2.2 Private projects** `Alpha`: every query is limited to the user's project.
- [x] **B2.3 Project API keys** `Alpha` †: credentials for the CLI and SDKs; create and revoke.
- [x] **B2.4 Provider key storage** `Alpha`: encrypted, never shown again, never logged.
- [ ] **B2.5 Retention period** `Launch`: scheduled deletion of old traces, per project.
- [ ] **B2.6 Server-side field masking** `Launch`: masks chosen fields before a trace is stored.
- [ ] **B2.7 Project deletion** `Launch`: removes datasets, traces, results, and keys.
- [ ] **B2.8 Team roles** `R3`
- [ ] **B2.9 Single sign-on** `Later`
- [ ] **B2.10 Audit logs** `Later`

### B3. Model connections

- [x] **B3.1 Provider interface** `Alpha`: one shared shape for requests, answers, tokens, and errors, over a library that knows many providers, so a new model needs no code.
- [x] **B3.2 OpenAI** `Alpha`
- [x] **B3.3 Gemini and Anthropic** `Alpha`
- [x] **B3.6 Custom connections** `Alpha` †: any compatible provider, by its address and key.
- [x] **B3.4 Price table** `Alpha` †: per-model prices used by estimates and actual cost.
- [ ] **B3.5 Application target** `Launch` †: calls a running app or agent over HTTP as one of the compared versions.
- [ ] **B3.7 Retiring models** `Launch` †: warns when a prompt or run uses a model that its provider will switch off, with the date and the suggested replacement.

### B4. Datasets

- [x] **B4.1 Upload** `Alpha`: CSV and JSONL; invalid rows are listed with reasons.
- [x] **B4.2 Versions** `Alpha`: never change after creation; runs point to an exact version.
- [ ] **B4.3 Cases from traces** `Launch`: saves a live trace as a test case.
- [ ] **B4.4 Generate from examples** `Launch`: new cases modelled on existing ones. *First to be cut if a day slips.*
- [ ] **B4.5 Generate from documents** `Later`: with variety controls.
- [ ] **B4.6 Images, audio, and PDFs** `Later`

### B5. Prompt management

- [x] **B5.1 Prompt versions** `Alpha`: prompt, model, and settings, frozen on creation.
- [ ] **B5.2 Release labels** `Launch`: movable labels, such as `production`.
- [ ] **B5.3 Rollback** `Launch`: moves a label back to an earlier version.
- [ ] **B5.4 Fetch by label** `Launch`: endpoint the SDK uses to load the released prompt.
- [ ] **B5.5 Approval steps** `Later`
- [ ] **B5.6 Change webhooks** `Later`
- [ ] **B5.7 Agent skill versions** `R4`: store, label, and trace skill files.

### B6. Experiment runner

- [ ] **B6.1 Run setup** `Alpha`: dataset version, two versions, scorers, one primary metric, tolerance, and cost and response-time limits.
- [x] **B6.2 Cost estimate** `Alpha`: shown and confirmed before the run starts.
- [x] **B6.3 Spending cap** `Alpha`: stops the run when actual cost reaches it.
- [x] **B6.4 Parallel execution** `Alpha`: cases × versions × repeats, three repeats by default, with a parallel-call limit.
- [x] **B6.5 Retries** `Alpha`: temporary errors retry up to three times.
- [x] **B6.6 Resume and cancel** `Alpha`: one result per run, version, case, and repeat, so resuming never duplicates.
- [x] **B6.7 Caching** `Alpha`: reuses identical calls, while keeping the repeats within a run independent.
- [x] **B6.8 Repeat a past run** `Alpha`: same prompt, model, and settings.
- [ ] **B6.9 Runs across several servers** `Later`
- [ ] **B6.10 Public benchmarks** `R4`: two first, then more.

### B7. Scorers

- [ ] **B7.1 Scorer interface** `Alpha`: versioned; returns a value and a reason; works on both results and traces.
- [ ] **B7.2 Code checks** `Alpha`: exact, contains, regex, and JSON schema.
- [ ] **B7.3 AI judge** `Alpha`: custom pass/fail rubric with a chosen judge model.
- [ ] **B7.4 Answer relevance** `Launch`
- [ ] **B7.5 Source support** `Launch`
- [ ] **B7.6 Search quality** `Launch`
- [ ] **B7.7 Tool use** `Launch`
- [ ] **B7.8 Safety** `Launch`
- [ ] **B7.9 Custom Python and TypeScript scorers** `R1`: depends on B7.10.
- [ ] **B7.10 Isolated container** `R1`: no network, strict time and memory limits.
- [ ] **B7.11 Conversation simulation** `R1`: simulated users in text; voice is `Later`.
- [ ] **B7.12 Hosted tools** `Later`: reuses the isolated container.
- [ ] **B7.13 Head-to-head judging and judge panels** `Later`
- [ ] **B7.14 Conversation, image, and voice metrics** `Later`

### B8. Statistics and verdicts

- [ ] **B8.1 Combine repeats** `Alpha`: majority for pass/fail, mean for numeric.
- [ ] **B8.2 Pass/fail interval** `Alpha`: 95%, Newcombe paired method.
- [ ] **B8.3 Numeric interval** `Alpha`: 95%, bootstrap resampling of cases.
- [ ] **B8.4 Verdict rules** `Alpha`: ship, don't ship, or not enough evidence, including the 50-case minimum and the "better" or "no worse" wording.
- [ ] **B8.5 Verdict blocks** `Alpha`: no verdict above 5% failed calls; no "ship" from an unchecked judge.
- [ ] **B8.6 Cases still needed** `Alpha`: estimates how many more would give a clear answer.
- [ ] **B8.7 Report data** `Alpha`: verdict, interval, cost, response time, and every changed case.
- [ ] **B8.8 Comparing more than two versions** `Later`: needs a correction for multiple comparisons.

### B9. Human review and judge check

- [ ] **B9.1 Ratings** `Alpha`: rating and note; the judge's score is withheld by the API until the reviewer has rated.
- [ ] **B9.2 Agreement report** `Alpha`: raw agreement, wrongly passed, wrongly failed, and Cohen's kappa.
- [ ] **B9.3 Judge approval** `Alpha`: needs 50 ratings and a kappa of at least 0.6.
- [ ] **B9.4 Approval reset** `Alpha`: triggered by a change to the rubric or judge model.
- [ ] **B9.5 Review queue** `Launch`: one queue fed by both runs and live traces.
- [ ] **B9.6 Assignment** `Later`
- [ ] **B9.7 Judge drift reminders** `Later`

### B10. Tracing and monitoring

- [ ] **B10.1 Trace intake** `Launch`: OpenTelemetry endpoint for model, tool, and search steps.
- [ ] **B10.2 Trace storage and search** `Launch`: nested steps, with filters.
- [ ] **B10.3 Sessions and users** `Launch`: group and filter by either.
- [ ] **B10.4 Live scoring** `Launch`: scores a sample of new traces with the same scorers as runs. *Third to be cut.*
- [ ] **B10.5 Dashboard data** `Launch`: quality, cost, response time, and traffic. *Third to be cut.*
- [ ] **B10.6 Alerts** `R2`: webhook, Slack, and email.
- [ ] **B10.7 Topic grouping** `R2`: groups of similar failures.
- [ ] **B10.8 Re-score past traffic** `Later`
- [ ] **B10.9 Usage analytics** `Later`
- [ ] **B10.10 Custom dashboard queries** `Later`

### B11. Data access

- [ ] **B11.1 Export** `Launch`: CSV and JSONL for results and traces.
- [ ] **B11.2 SQL queries** `Later`
- [ ] **B11.3 Scheduled exports** `Later`
- [ ] **B11.4 MCP server** `R1`: reads results and starts runs; stored answers are treated as data, never instructions.

### B12. Attack testing and protection

- [ ] **B12.1 Attack test set** `Launch`: 30 original tests for prompt injection, jailbreaks, and data leaks. *Second to be cut.*
- [ ] **B12.2 Attack runner and pass rules** `Launch`: requires confirmed permission to test the target. *Second to be cut.*
- [ ] **B12.3 Guardrails** `R3`: block rules for personal data and banned text.
- [ ] **B12.4 Model file and code scans** `R4`
- [ ] **B12.5 Scan findings on pull requests** `Later`
- [ ] **B12.6 More attack types and compliance reports** `Later`

### B13. Improvement tools

- [ ] **B13.1 Playground calls** `Launch`: runs two prompts or models on one input without creating a run. *First to be cut.*
- [ ] **B13.2 Prompt optimizer** `R2`: suggests variants and tests them on held-back cases.
- [ ] **B13.3 AI assistant** `R2`: answers questions about results and drafts scorers.

### B14. Model gateway

- [ ] **B14.1 Single endpoint** `R3`: one address for every provider, using project keys.
- [ ] **B14.2 Budgets** `R3`
- [ ] **B14.3 Fallbacks** `R3`

---

## 2. SDKs

### S1. Python SDK

- [ ] **S1.1 Package and client** `Launch`: installable package with project key setup.
- [ ] **S1.2 Tracing** `Launch`: decorator and context manager for model, tool, and search steps, built on OpenTelemetry.
- [ ] **S1.3 Sessions and users** `Launch`: attach both to a trace.
- [ ] **S1.4 Background sending** `Launch`: batches, and never blocks or crashes the host app.
- [ ] **S1.5 Masking before sending** `Launch`: private fields never leave the app.
- [ ] **S1.6 Prompt fetch** `Launch`: loads a prompt by label, with a local cache if Giusto is unreachable †.
- [ ] **S1.7 Framework integrations** `Later`

### S2. TypeScript SDK

- [ ] **S2.1 Tracing** `R3`: matches S1.2 to S1.5.
- [ ] **S2.2 Prompt fetch** `R3`: matches S1.6.
- [ ] **S2.3 Framework integrations** `Later`

---

## 3. Command line and CI

### C1. Command line

- [ ] **C1.1 Connect** `Alpha` †: server address and project key.
- [ ] **C1.2 Config file** `Alpha`: dataset, versions, scorers, and limits.
- [ ] **C1.3 Run** `Alpha`: shows the estimate, asks for confirmation (skippable in CI †), then live progress.
- [ ] **C1.4 Verdict output** `Alpha`: a summary, plus JSON for scripts †.
- [ ] **C1.5 Exit codes** `Alpha`: "don't ship" fails; "not enough evidence" has its own code †.

### C2. CI

- [ ] **C2.1 GitHub Action** `Launch`: runs the config file on a pull request.
- [ ] **C2.2 Pull request comment** `Launch`: verdict, interval, cost, and a report link.
- [ ] **C2.3 Other CI systems** `Later`

---

## 4. Web app

TypeScript and Next.js, in its own repo. Each feature names the backend work it waits for.

### W1. Foundation

- [ ] **W1.1 App shell** `Alpha`: navigation, project switcher, component library, and generated API client. *Needs B1.4.*
- [ ] **W1.2 Sign-in** `Alpha`: *Needs B2.1.*
- [ ] **W1.3 Project settings** `Alpha`: provider keys and API keys. *Needs B2.3, B2.4.*
- [ ] **W1.4 Plain-text answers** `Alpha`: one component that shows model answers and never renders them as HTML.
- [ ] **W1.5 Privacy settings** `Launch`: masking, retention, and project deletion. *Needs B2.5 to B2.7.*
- [ ] **W1.6 Team roles** `R3`: *Needs B2.8.*

### W2. Datasets

- [ ] **W2.1 Upload** `Alpha`: with invalid rows and reasons. *Needs B4.1.*
- [ ] **W2.2 Dataset and version browser** `Alpha`: *Needs B4.2.*
- [ ] **W2.3 Generate cases** `Launch`: review before saving. *Needs B4.4.*

### W3. Prompts

- [ ] **W3.1 Version editor and history** `Alpha`: *Needs B5.1.*
- [ ] **W3.2 Labels and rollback** `Launch`: *Needs B5.2, B5.3.*
- [ ] **W3.3 Playground** `Launch`: side by side, then save as a version. *Needs B13.1.*
- [ ] **W3.4 Prompt optimizer** `R2`: *Needs B13.2.*
- [ ] **W3.5 Shared live editing** `Later`
- [ ] **W3.6 Skill versions** `R4`: *Needs B5.7.*

### W4. Experiments

- [ ] **W4.1 Scorer setup** `Alpha`: code checks and judge rubrics. *Needs B7.1 to B7.3.*
- [ ] **W4.2 Run setup** `Alpha`: versions, primary metric, tolerance, limits, and estimate. *Needs B6.1, B6.2.*
- [ ] **W4.3 Live progress** `Alpha`: with cancel and resume. *Needs B1.5, B6.6.*
- [ ] **W4.4 Verdict report** `Alpha`: verdict, interval drawn against the tolerance, plain-language reason, cost, and response time. *Needs B8.7.*
- [ ] **W4.5 Changed cases** `Alpha`: side-by-side answers, filtered by better or worse. *Needs B8.7.*
- [ ] **W4.6 Custom scorer editor** `R1`: *Needs B7.9.*
- [ ] **W4.7 Simulated conversations** `R1`: *Needs B7.11.*
- [ ] **W4.8 Benchmarks** `R4`: *Needs B6.10.*

### W5. Review

- [ ] **W5.1 Blind rating** `Alpha`: answer first, judge's score only after rating. *Needs B9.1.*
- [ ] **W5.2 Judge check report** `Alpha`: agreement, error types, kappa, and approval status. *Needs B9.2, B9.3.*
- [ ] **W5.3 Review queue** `Launch`: *Needs B9.5.*
- [ ] **W5.4 Assignment and custom review screens** `Later`: *Needs B9.6.*

### W6. Monitoring

- [ ] **W6.1 Trace list and search** `Launch`: *Needs B10.2.*
- [ ] **W6.2 Trace view** `Launch`: nested steps, scores, and "save as test case". *Needs B10.2, B4.3.*
- [ ] **W6.3 Sessions and users** `Launch`: *Needs B10.3.*
- [ ] **W6.4 Live scoring setup** `Launch`: scorers and sample rate. *Needs B10.4.*
- [ ] **W6.5 Dashboard** `Launch`: one page. *Needs B10.5.*
- [ ] **W6.6 Export** `Launch`: *Needs B11.1.*
- [ ] **W6.7 Alert rules** `R2`: *Needs B10.6.*
- [ ] **W6.8 Topic groups** `R2`: *Needs B10.7.*
- [ ] **W6.9 Custom dashboards** `Later`: *Needs B10.10.*

### W7. Security and assistant

- [ ] **W7.1 Attack tests** `Launch`: permission confirmation and results. *Needs B12.1, B12.2.*
- [ ] **W7.2 AI assistant** `R2`: *Needs B13.3.*
- [ ] **W7.3 Gateway and guardrail settings** `R3`: *Needs B12.3, B14.1 to B14.3.*
- [ ] **W7.4 Scan results** `R4`: *Needs B12.4.*

---

## 5. Delivery

### D1. Deployment

- [ ] **D1.1 Docker Compose** `Alpha`: starts the API, worker, PostgreSQL, Redis, and a published web app image, so one clone is enough.
- [ ] **D1.2 Sample data** `Alpha`: first verdict within 10 minutes of cloning.
- [ ] **D1.3 Public demo** `Alpha`: read-only, saved results, no model charges. Leads with a higher average that is still "not enough evidence".
- [ ] **D1.4 Kubernetes and Terraform** `Later`

### D2. Proof that it works

- [ ] **D2.1 1,000-run simulation** `Alpha`: identical versions wrongly called better or worse at most 7% of the time.
- [ ] **D2.2 Statistics cross-check** `Alpha`: against SciPy and published examples.
- [ ] **D2.3 Project separation tests** `Alpha`: automated attempts to read another project's data.
- [ ] **D2.4 Stopped-worker test** `Alpha`: no lost or duplicated results.
- [ ] **D2.5 Speed test** `Launch`: 100 cases × 2 versions × 3 repeats in under 5 minutes.
- [ ] **D2.6 Launch coverage** `Launch`: an automated test for every `Alpha` and `Launch` item.

### D3. Open source

- [ ] **D3.1 Repository files** `Alpha`: README with credits, Apache 2.0 license, contribution guide, and security policy. Both repos.
- [ ] **D3.2 Dependency license check** `Alpha`: also fails if any of the four reference tools appears.
- [ ] **D3.3 Design notes** `Alpha`: one short note per major decision, continuing through every release.
- [ ] **D3.4 User docs** `Launch`
- [ ] **D3.5 Public roadmap** `Launch`: one issue per post-launch item.
- [ ] **D3.6 Demo recording and case study** `Launch`

---

## Build order

Backend work comes first within each step; the web app follows against the published API contract.

| Step | Days | Backend, SDK, and CLI | Web app | Delivery |
| --- | --- | --- | --- | --- |
| 1. Foundation | 1–2 | B1.1–B1.4, B2.1–B2.4, B3.1–B3.4 | W1.1–W1.4 | D1.1, D2.3, D3.1–D3.3 |
| 2. Evaluations | 3–4 | B1.5, B4.1–B4.2, B5.1, B6.1–B6.8, B7.1–B7.3, C1.1–C1.3 | W2.1–W2.2, W3.1, W4.1–W4.3 | D2.4 |
| 3. Verdicts and review | 5–6 | B8.1–B8.7, B9.1–B9.4, C1.4–C1.5 | W4.4–W4.5, W5.1–W5.2 | D2.1–D2.2 |
| **4. Public alpha** | **7** | Core acceptance checks | Core acceptance checks | D1.2–D1.3 |
| 5. Monitoring | 8–9 | B2.5–B2.7, B4.3, B5.2–B5.4, B9.5, B10.1–B10.5, B11.1, S1.1–S1.6 | W1.5, W3.2, W5.3, W6.1–W6.6 | |
| 6. Metrics and attack tests | 10–11 | B3.5, B3.7, B4.4, B7.4–B7.8, B12.1–B12.2, B13.1 | W2.3, W3.3, W7.1 | |
| 7. Connect and harden | 12–13 | C2.1–C2.2 | Fixes | D2.5–D2.6, D3.4 |
| **8. Public launch** | **14** | Launch blockers only | Launch blockers only | D3.5–D3.6 |
| 9. R1 | After | B7.9–B7.11, B11.4 | W4.6–W4.7 | |
| 10. R2 | After | B10.6–B10.7, B13.2–B13.3 | W3.4, W6.7–W6.8, W7.2 | |
| 11. R3 | After | B2.8, B12.3, B14.1–B14.3, S2.1–S2.2 | W1.6, W7.3 | |
| 12. R4 | After | B5.7, B6.10, B12.4 | W3.6, W4.8, W7.4 | |
| 13. Later | On request | Every `Later` item | Every `Later` item | D1.4 |

## Decisions needed

Each has a working assumption, already used above.

| # | Question | Needed by | Assumption |
| --- | --- | --- | --- |
| 1 | The CLI works through the API, so how does a GitHub-hosted runner reach a self-hosted Giusto? | Step 7 | The Action accepts a server address, or starts Giusto with Docker Compose inside the job |
| 2 | The workflow lets users compare a running app or agent, but the feature scope never schedules it. When does it ship? | Step 6 | `Launch`, as a basic HTTP target (B3.5), because attack tests also need a target |
| 3 | Do library metrics that use an AI model also need the judge check before they can drive a verdict? | Step 6 | Yes, otherwise they bypass the rule that sets Giusto apart |
| 4 | There are 30 attack tests, but a verdict needs 50 cases. What do attack tests report? | Step 6 | Pass and fail counts, with no release verdict |
| 5 | The simulation counts "worse" results, but the verdict rules define only "better". What is "worse"? | Step 3 | The whole interval is below zero |
| 6 | What happens when an even number of repeats ties on a pass/fail score? | Step 3 | Only odd repeat counts are allowed for pass/fail |
| 7 | Which use case supplies the sample dataset? (Still open) | Step 4 | Customer support replies |

## Scope coverage

Every feature in the original scope, and where it is built.

| Feature | Built in |
| --- | --- |
| Release verdict | B8.1–B8.8, W4.4–W4.5 |
| Judge check | B9.1–B9.4, B9.7, W5.1–W5.2 |
| Datasets | B4.1–B4.3, B4.6, W2.1–W2.2 |
| Experiments | B6.1–B6.9, W4.2–W4.5 |
| Code checks | B7.2, B7.9, W4.1, W4.6 |
| AI judges | B7.3, B7.13, W4.1 |
| Metric library | B7.4–B7.8, B7.14 |
| Synthetic data | B4.4–B4.5, W2.3 |
| Conversation simulation | B7.11, W4.7 |
| Public benchmarks | B6.10, W4.8 |
| Playground | B13.1, W3.3, W3.5 |
| Prompt management | B5.1–B5.6, W3.1–W3.2 |
| Prompt optimizer | B13.2, W3.4 |
| Agent skill versions | B5.7, W3.6 |
| AI assistant | B13.3, W7.2 |
| Hosted functions | B7.9–B7.10, B7.12, W4.6 |
| Tracing | B10.1–B10.2, S1.2, S1.7, S2.3, W6.1–W6.2 |
| Sessions and users | B10.3, B10.9, S1.3, W6.3 |
| Dashboards | B10.5, B10.10, W6.5, W6.9 |
| Live scoring | B10.4, B10.8, W6.4 |
| Alerts | B10.6, W6.7 |
| Human review | B9.1, B9.5–B9.6, W5.1, W5.3–W5.4 |
| Topic grouping | B10.7, W6.8 |
| Data access | B1.4, B11.1–B11.3, W6.6 |
| Attack testing | B12.1–B12.2, B12.6, W7.1 |
| Model file and code scans | B12.4–B12.5, W7.4 |
| Guardrails | B12.3, W7.3 |
| Model gateway | B14.1–B14.3, W7.3 |
| Command line and CI | C1.1–C1.5, C2.1–C2.3 |
| MCP server | B11.4 |
| SDKs | S1.1–S1.6, S2.1–S2.2 |
| Access control | B2.1–B2.3, B2.8–B2.10, W1.2, W1.6 |
| Deployment | D1.1, D1.4 |
