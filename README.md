# CAMPAIGN

Code to reproduce the experimental campaign of the thesis *Optimization of Assembly Scheduling Using SCT and MILP*.
Starting from the SALBP instances, it generates scheduling instances with constraints (automata and supervisory control theory),
synthesizes their guards, supervisors and precedences with Supremica, and solves variants V1-V6 of the MILP model with Gurobi.

The repository contains only the files used by `LINUX_KIT/final_pipeline.sh` (`full` and `smoke` modes) and the unit
tests. `.gitignore` is an allow-list: everything is ignored except the listed files.

## Structure

| Folder | Contents |
|---|---|
| `LINUX_KIT/` | the pipeline: `final_pipeline.sh`, `final_pipeline.py`, `milp_scheduler.py`, `final_config.json` (campaign parameters), `EXCLUDED_BASES.txt` |
| `campaign/` | candidate generation, acceptance checks, instance preparation, MILP runs |
| `frameworkConstr/` | constraint language and translation into automata |
| `pythonCode/sct_milp/` | MILP model, reading of automata and guards, solution validator |
| `tools/guards_cli/` | scripts that call Supremica (BDD) and the Waters command-line tool |
| `config/campaign.cfg` | Supremica and Java paths and settings read by the code |
| `instances/` | input data (SALBP graphs in `salbp/`; `extended/` and `constraints/` are used only by the tests) |

## External dependencies

| Dependency | Version | Notes |
|---|---|---|
| Python | 3.14.3 | version the code was developed with |
| gurobipy | 13.0.2 | requires **your own Gurobi license** (not included). Work is comparable only with the same Gurobi version |
| networkx | 3.6.1 | |
| pytest | 9.1.1 | only for the tests |
| Java | 8 (1.8.0_471) | requires `jjs` (Nashorn). Nashorn exists in JDKs up to 14: the script also looks for a JDK 11 with `jjs`. The version used by a run is recorded in `run_manifest.json` |
| Supremica / Waters | 2.7.1 | **not included** (see below) |

**Supremica.** It is the Waters/Supremica IDE, developed at the University of Waikato and at Chalmers University of
Technology. It must be obtained separately, in version 2.7.1, from the Waters/Supremica distribution or from its
authors; this repository does not contain a verified download address. The `waters/` folder containing
`Supremica.jar` is required. The version the code was developed with can be identified by the SHA-256 hashes:

```
93d802fdd5a853d1bc7d806f32db6537cacca8e97907b5d07f8cbea8d60d7c3d  Supremica.jar
5800903c79f1c7ca8cb03b65832e4c0a42051a42d9d8628dfa3c8a1ab596c233  SupremicaLib.jar
```

## Installation (Linux)

```bash
git clone https://github.com/pnocerino/sct-milp-thesis.git CAMPAIGN && cd CAMPAIGN
python3 -m venv ../venv && source ../venv/bin/activate
pip install gurobipy==13.0.2 networkx==3.6.1 pytest==9.1.1
export GRB_LICENSE_FILE=/path/to/gurobi.lic      # not needed if the license is in ~/gurobi.lic
export SUPREMICA_HOME=/path/to/supremica/waters  # folder containing Supremica.jar
export JJS=/path/to/jdk/bin/jjs                  # not needed if jjs is in the PATH or in ~/jdk-11*/bin
```

At every start `final_pipeline.sh` writes `SUPREMICA_HOME`, `JJS` and `JAVA` into the corresponding lines of
`config/campaign.cfg` (the file is under version control: on a machine with different paths it therefore shows up as modified).
`JAVA` defaults to the `java` in the folder of `jjs`. The variable `PYTHON` selects the interpreter (default `python3`).

## Running

```bash
bash LINUX_KIT/final_pipeline.sh smoke 2     # short test: MERTENS and JACKSON, 1 instance per base, V1-V6, WorkLimit 200
bash LINUX_KIT/final_pipeline.sh full        # full campaign; second argument: MILP processes (default 14)
```

The script starts the pipeline in the background (`setsid nohup`) and exits. The parameters are in
`LINUX_KIT/final_config.json` (bases, quotas, timeouts, Java memory, variants, seed, WorkLimit) and in
`config/campaign.cfg` (thresholds and WorkLimit of check 6). With the included configuration, each synthesis JVM can use
up to 32 GB (`java_options`) and two bases are synthesized in parallel. The environment variable
`FINAL_JAVA_OPTIONS`, if set, replaces `java_options`.

Progress (with `ROOT` = `smoke` or `full`):

```bash
tail -f ROOT/logs/pipeline.log          # generation, synthesis, queuing of the runs
tail -f ROOT/results/progress.log       # one line per finished MILP run
ls ROOT/results/running/                # runs in progress
```

## Stop and resume

| Action | Command | Effect |
|---|---|---|
| Clean stop | `touch ROOT/STOP` | no new candidate or MILP run is started; whatever is in progress finishes. Exit code 3 |
| Immediate stop | `kill -TERM "$(cat ROOT/final_pipeline.pid)"` | JVMs and MILP processes are terminated; interrupted steps leave no results. Exit code 143 |
| Resume | the same start command | the `STOP` file is removed; what is complete is skipped, the rest is redone |

Do not use `kill -9` on the main process: the child processes would remain active.

## Where the results go

Everything in `CAMPAIGN/<mode>/` (`full/` or `smoke/`), ignored by git.

| Path | Contents |
|---|---|
| `run_manifest.json` | parameters, versions, SHA-256 of code and configuration, machine; one entry for each resume |
| `forced/`, `mixed/` | one folder per candidate: instance, automata, guards, supervisors, precedences, records |
| `campaign_report.md` | instances requested and obtained per base |
| `stage_1_summary.csv` … `stage_4_summary.csv` | per-stage summaries |
| `results/results_forced.csv`, `results/results_mixed.csv` | one row per MILP run (separator `;`, decimal comma) |
| `results/<family>/<instance>/` | JSON records of the runs (with the trajectories), Gurobi logs, linear relaxations |
| `logs/` | logs of the pipeline and of the individual instances |

A results folder must be resumed with the same MILP configuration it was created with. For a new campaign,
use a `full/` folder that does not exist.

## Tests

From the `CAMPAIGN` folder, with the venv, a Gurobi license and a `config/campaign.cfg` that points to Supremica and Java
(the tests use the file as it is: edit the lines `SUPREMICA_HOME`, `JJS`, `JAVA`, or run the smoke test first,
which writes them):

```bash
python3 -m pytest frameworkConstr/tests -q -p no:cacheprovider
python3 -m pytest pythonCode/tests -q -p no:cacheprovider
python3 -m pytest campaign/tests -q -p no:cacheprovider
```

Some of the tests run Supremica and Gurobi. Some tests are reported as skipped because they require data that is not
part of the repository: `campaign/tests/test_v5.py` and `campaign/tests/test_v6.py` (an instance from a previous
campaign) and one test of `pythonCode/tests/test_batch.py` (a reference log).
