# AI Development Log

I designed and built FieldOps Intelligence, using **Claude Code** as a coding assistant to speed up drafting. This
log records where AI-generated output needed correcting, and **how the checks I required at every step caught it**.

Every entry is a real event from this project, and each fix can be found in the code or tests named. It is a record of
the notable catches, not a complete history of every change.

**Contents**

- [How I worked with AI](#how-i-worked-with-ai)
- [Summary](#summary)
- [Log by task](#log-by-task)
- [What I took from it](#what-i-took-from-it)
- [Re-running the checks yourself](#re-running-the-checks-yourself)

---

## How I worked with AI

| My role | The assistant's role |
|---|---|
| Planned the project and broke it into steps, each with its own requirements | Drafted code, SQL, tests and documentation for the current step |
| Made the design decisions (for example, Raw → Clean → Database, what gets fixed vs excluded, what the repository shows) | Laid out options and trade-offs when asked |
| Reviewed every result: test runs, screenshots, documents and the published GitHub page, and sent back what needed changing | Ran the commands, tests and dashboard that the working rules required |
| Owned the final say on what was accepted | Made the corrections |

AI was a drafting tool, not the decision-maker. The working rules I set for every step were:

1. **Nothing counts as working until it has been run.** A query is run against the database, a test suite is run,
   a page is opened and looked at.
2. **Check against a known answer.** The generator plants a recorded set of problems (`data_quality_manifest.json`),
   so "it found 30 problems" can be checked as "it found *the right* 30".
3. **Never discard data silently.** Anything rejected or excluded is listed with a reason.
4. **When a test fails, find out which side is wrong** before changing anything: the code or the test.

---

## Summary

| Kind of problem | Count | Examples |
|---|---:|---|
| AI-drafted code or SQL that was wrong | 3 | Case-sensitive status filter, invalid Python file, a cleaning step the pipeline never used |
| AI-drafted tests that were wrong | 2 | `None` vs `NaN`, an expectation that missed a cascade |
| AI-drafted documentation that was wrong | 3 | Invented example IDs, an inaccurate claim about an error message, an architecture flow that didn't match the code |
| Problems only visible by looking | 4 | Overlapping legend, cut-off labels, unreadable diagram on GitHub, cursor in a screenshot |
| Environment and tooling | 5 | UTF-16 `requirements.txt`, staged cache files, PowerShell `&&`, a misleading dependency check, Windows line endings |
| "Bugs" that turned out to be correct behaviour | 2 | Extra missing-field rows, extra rejected GPS points |

---

## Log by task

### SQL analytics

| | |
|---|---|
| **Task** | Turn a set of starter SQL queries into a reusable analytics module |
| **Drafted with AI** | Rewrote the file as named query constants with headings, then wrote filterable query functions for the dashboard |
| **What was wrong** | 1. The starter queries arrived as a `.py` file that was not valid Python (a line of plain text sat among the code), so it could not even be imported. 2. The AI-written "devices with the most errors" query filtered on `status = 'error'`, but the data stores `'ERROR'`. SQLite compares text case-sensitively, so the query **returned zero rows without any error**. |
| **How it was caught** | Importing the module failed. Running every query against the real database showed one returning nothing. |
| **Fix and verification** | Each query became a named constant. The filter was changed to `'ERROR'`, which finds 250 errors across 20 devices. The test `test_device_errors_over_time_agrees_with_original_query` now checks the original query against the dashboard's function. |

### Test suite

| | |
|---|---|
| **Task** | Build the pytest suite for the validation rules and analytics |
| **Drafted with AI** | Wrote fixtures, valid/invalid/edge-case tests, and a guard that fails the run if any test touches the real data |
| **What was wrong** | A new test assumed a blank pandas value is `None`. pandas stores it as `NaN`, so the test failed. |
| **How it was caught** | The test failed on its first run. Before changing anything, the failure was traced to decide whether the code or the test was wrong. |
| **Fix and verification** | The test was wrong, not the code. It now uses `pd.isna(...)` (`tests/test_validation.py`). The code was not changed to fit the test. |

### Dashboard

| | |
|---|---|
| **Task** | Build the five-section Streamlit dashboard |
| **Drafted with AI** | Layout, cached data access, Plotly charts and theme, plus `AppTest` tests for every page |
| **What was wrong** | 1. The dashboard tests could not import the dashboard's own helper modules. 2. A Streamlit option the AI used (`use_container_width`) was deprecated and produced warnings. 3. Visual problems no test caught: a chart legend covering its title, GPS anomaly labels cut off by too broad a text split, and a severity chart sorted in the wrong order. |
| **How it was caught** | 1–2: test output and warnings. 3: opening every page in a browser and looking at it. |
| **Fix and verification** | The dashboard folder was added to the import path. `width="stretch"` replaced the deprecated option. The legend moved to the title row, the label code now strips only the coordinate text (a regex on `" (lat …)"`), and severity bars sort by severity rank. Every page was rechecked in the browser. |

### Validation results vs planted problems

| | |
|---|---|
| **Task** | Confirm the validation engine finds exactly what the generator planted |
| **Drafted with AI** | Compared each check's output with the manifest |
| **What was wrong** | Nothing, but it looked wrong: validation reported **4 more** GPS rows with missing fields than were planted. |
| **How it was caught** | The counts didn't add up against the manifest. |
| **Fix and verification** | The 4 rows were traced to the generator: some "malformed" timestamps are written as blanks, and the engine correctly reports a blank as *missing*, not *invalid*. No code changed. The explanation is in the README and the data dictionary, so a reviewer doesn't hit the same puzzle. |

### Continuous integration

| | |
|---|---|
| **Task** | GitHub Actions workflow to run the tests on every push |
| **Drafted with AI** | The workflow (Python 3.12 and 3.13), and a script that turns test results into a readable summary with failure annotations |
| **What was wrong** | 1. `requirements.txt` had been created by `pip freeze` in Windows PowerShell, which wrote it as **UTF-16**. GitHub shows that as binary, and it is fragile for tools. 2. A dependency check run for Linux reported two packages as unavailable, which would have meant the CI couldn't install. |
| **How it was caught** | 1: inspecting the file's encoding. 2: questioning the result before acting on it. |
| **Fix and verification** | 1: re-encoded as UTF-8 with the same 40 pinned versions, then a clean install into a fresh environment passed all tests. 2: the check had only looked for one Linux platform tag. Rechecked with the tags CI actually uses, everything resolved, and no "fix" was needed. The first real CI run passed on both Python versions. |

### Data dictionary

| | |
|---|---|
| **Task** | Document every column of every dataset |
| **Drafted with AI** | Wrote the dictionary from the generator code, database schema and validation rules |
| **What was wrong** | Two example IDs in the first draft (a validation issue and a rejected row) were **plausible-looking but made up**. |
| **How it was caught** | Every example value was checked against the real files after drafting. |
| **Fix and verification** | Replaced with real records taken from the data (`GPS-001277`, `GPS-000517`). Every count and observed range in the document comes from a query against the real data; generator settings are labelled as such. |

### Architecture and the cleaning step

| | |
|---|---|
| **Task** | Write `docs/architecture.md`, and build the cleaning module the plan's architecture called for |
| **Drafted with AI** | The cleaning module, a one-command pipeline, tests, and the architecture document |
| **What was wrong** | 1. The plan's architecture diagram showed processing → validation → database, but the code did validation and the database side by side and **had no processing step at all**. Copying the plan's diagram would have documented a system that didn't exist. 2. Once built, the cleaning output wasn't used by anything: the database was still loaded from the raw files. 3. A draft sentence claimed a failed import "names the row and the rule". The error message actually gave only counts. |
| **How it was caught** | 1–2: comparing the plan against the code before writing about it. 3: checking each claim in the document against the code. |
| **Fix and verification** | 1–2: I chose Raw → Clean → Database. Cleaning now feeds a strict import (25,719 rows, 0 rejected), and the document describes the real flow. 3: **the code was fixed rather than the sentence softened**. The pipeline now writes the refused rows and reasons to a file, and `test_pipeline_command_reports_refused_rows_if_cleaning_ever_misses_one` proves it. |

### Testing the cleaning tests

| | |
|---|---|
| **Task** | Make sure the 46 new cleaning tests could actually fail |
| **Drafted with AI** | Tests for every fix and exclusion rule, plus end-to-end checks against the manifest |
| **What was wrong** | 1. All tests passed on the first run, which can also mean the tests are too weak. 2. A later test expected 1 refused row but got 3. |
| **How it was caught** | 1: deliberately breaking the code. 2: the test failed. |
| **Fix and verification** | 1: two bugs were planted on purpose (removing the battery rounding, disabling the coordinate swap). Both were caught by the right tests, then the original code was restored and compared byte for byte. 2: the extra 2 rows were the refused job's GPS points, refused because their job was. The code was right and the test's expectation was too narrow, so the test now checks the whole chain explicitly. |

### Publishing to GitHub

| | |
|---|---|
| **Task** | Create the repository, ignore rules and first commit, then polish the README as it appears on GitHub |
| **Drafted with AI** | `.gitignore`, `.gitattributes`, commits, the push, and README changes |
| **What was wrong** | 1. The first staging attempt included Python cache files, the database and generated data, because the new `.gitignore` had not actually been saved. 2. On the live GitHub page, the architecture diagram was squeezed too small to read, and its last box was cut off. 3. The quick-start used `&&`, which Windows PowerShell 5.1 doesn't support. 4. The main screenshot had the mouse cursor in the middle of a chart. |
| **How it was caught** | 1: listing every staged file before committing. 2 and 4: viewing the published page. 3: reviewing commands against the shells people actually use. |
| **Fix and verification** | 1: everything was unstaged, the ignore file written and the staging repeated. Nothing unwanted ever reached a commit. 2: the diagram was redrawn top to bottom and rechecked on GitHub. 3: one command per line. 4: screenshot retaken. Before any push, a from-scratch rebuild in a temporary folder reproduced every number in the docs. |

### Final completion check

| | |
|---|---|
| **Task** | Confirm the finished project works for someone starting from nothing |
| **Drafted with AI** | A full run-through from a fresh clone of the GitHub repository: new virtual environment, install, generate, validate, pipeline, tests |
| **What was wrong** | Everything worked, but on Windows, regenerating the data made git report the manifest as changed. That contradicted the README's claim that the data is recreated byte for byte. The generator wrote its CSVs with Unix line endings but the manifest with Windows ones, and the cleaning output had the same mismatch. |
| **How it was caught** | Running `git status` after regenerating in the fresh clone, which is exactly what a reviewer on Windows would see. |
| **Fix and verification** | Every generated file is now written with Unix line endings on every OS. A new test checks every generated and cleaned file for Windows line endings, and it was confirmed to fail when the fix is removed. |

---

## What I took from it

- **Silent failures are the dangerous ones.** The worst bug here, the `'error'` vs `'ERROR'` filter, raised no error.
  It just returned nothing. Only running the query against real data showed it.
- **A failing test is a question, not an instruction.** In two cases the test was wrong and the code was right.
  Changing the code to make them pass would have broken correct behaviour.
- **A passing test suite needs testing too.** Breaking the code on purpose is a cheap way to find out whether the
  tests would notice.
- **Documentation drifts from the code faster than code does.** Every number, example and claim in the docs was
  checked against the running system. One false claim was fixed by changing the code to make it true.
- **Some problems are only visible by looking.** Layout, readability and how a page renders on GitHub needed a human
  look, not a test.
- **AI suggestions need the same review as anyone else's.** The original plan proposed an architecture the code didn't
  match. Checking it before documenting it led to a better design.

---

## Re-running the checks yourself

```bash
python -m pytest                                # 249 tests, including the ones named above
python -m src.data_generation.generate_data     # regenerates data/raw byte for byte (seed 42)
python -m src.validation.quality_checks         # 150 issues: 30 critical, 120 high
python -m src.pipeline                          # 25,719 rows kept, 301 excluded, 0 refused by the database
```
