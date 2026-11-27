# CAMPAIGN

Codice per riprodurre la campagna sperimentale della tesi *Optimization of Assembly Scheduling Using SCT and MILP*.
A partire dalle istanze SALBP genera istanze di scheduling con vincoli (automi e supervisory control theory),
ne sintetizza guardie, supervisori e precedenze con Supremica, e risolve le varianti V1-V6 del modello MILP con Gurobi.

Il repository contiene solo i file usati da `LINUX_KIT/final_pipeline.sh` (modalità `full` e `smoke`) e gli unit
test. `.gitignore` è una lista di inclusione: tutto è ignorato tranne i file elencati.

## Struttura

| Cartella | Contenuto |
|---|---|
| `LINUX_KIT/` | la pipeline: `final_pipeline.sh`, `final_pipeline.py`, `milp_scheduler.py`, `final_config.json` (parametri della campagna), `EXCLUDED_BASES.txt` |
| `campaign/` | generazione dei candidati, controlli di accettazione, preparazione delle istanze, run MILP |
| `frameworkConstr/` | linguaggio dei vincoli e traduzione in automi |
| `pythonCode/sct_milp/` | modello MILP, lettura di automi e guardie, validatore delle soluzioni |
| `tools/guards_cli/` | script che chiamano Supremica (BDD) e il tool a riga di comando di Waters |
| `config/campaign.cfg` | percorsi di Supremica e Java e impostazioni lette dal codice |
| `instances/` | dati di input (grafi SALBP in `salbp/`; `extended/` e `constraints/` sono usati solo dai test) |

## Dipendenze esterne

| Dipendenza | Versione | Note |
|---|---|---|
| Python | 3.14.3 | versione con cui il codice è stato sviluppato |
| gurobipy | 13.0.2 | serve una **licenza Gurobi propria** (non inclusa). Il Work è confrontabile solo con la stessa versione di Gurobi |
| networkx | 3.6.1 | |
| pytest | 9.1.1 | solo per i test |
| Java | 8 (1.8.0_471) | serve `jjs` (Nashorn). Nashorn esiste nei JDK fino al 14: lo script cerca anche un JDK 11 con `jjs`. La versione usata da una run è registrata in `run_manifest.json` |
| Supremica / Waters | 2.7.1 | **non inclusa** (vedi sotto) |

**Supremica.** È l'IDE Waters/Supremica, sviluppato alla University of Waikato e alla Chalmers University of
Technology. Va ottenuta separatamente, nella versione 2.7.1, dalla distribuzione di Waters/Supremica o dai suoi
autori; questo repository non contiene un indirizzo di download verificato. Serve la cartella `waters/` che contiene
`Supremica.jar`. La versione con cui è stato sviluppato il codice si riconosce dagli SHA-256:

```
93d802fdd5a853d1bc7d806f32db6537cacca8e97907b5d07f8cbea8d60d7c3d  Supremica.jar
5800903c79f1c7ca8cb03b65832e4c0a42051a42d9d8628dfa3c8a1ab596c233  SupremicaLib.jar
```

## Installazione (Linux)

```bash
git clone <repository> CAMPAIGN && cd CAMPAIGN
python3 -m venv ../venv && source ../venv/bin/activate
pip install gurobipy==13.0.2 networkx==3.6.1 pytest==9.1.1
export GRB_LICENSE_FILE=/percorso/gurobi.lic      # non serve se la licenza è in ~/gurobi.lic
export SUPREMICA_HOME=/percorso/supremica/waters  # cartella con Supremica.jar
export JJS=/percorso/jdk/bin/jjs                  # non serve se jjs è nel PATH o in ~/jdk-11*/bin
```

A ogni avvio `final_pipeline.sh` scrive `SUPREMICA_HOME`, `JJS` e `JAVA` nelle righe corrispondenti di
`config/campaign.cfg` (il file è versionato: su una macchina con percorsi diversi risulta quindi modificato).
`JAVA` è per default il `java` della cartella di `jjs`. La variabile `PYTHON` sceglie l'interprete (default `python3`).

## Esecuzione

```bash
bash LINUX_KIT/final_pipeline.sh smoke 2     # prova breve: MERTENS e JACKSON, 1 istanza per base, V1-V6, WorkLimit 200
bash LINUX_KIT/final_pipeline.sh full        # campagna completa; secondo argomento: processi MILP (default 14)
```

Lo script avvia la pipeline in background (`setsid nohup`) e termina. I parametri sono in
`LINUX_KIT/final_config.json` (basi, quote, timeout, memoria Java, varianti, seed, WorkLimit) e in
`config/campaign.cfg` (soglie e WorkLimit del check 6). Con la configurazione inclusa, ogni JVM di sintesi può usare
fino a 32 GB (`java_options`) e due basi sono sintetizzate in parallelo. La variabile d'ambiente
`FINAL_JAVA_OPTIONS`, se impostata, sostituisce `java_options`.

Avanzamento (con `ROOT` = `smoke` o `full`):

```bash
tail -f ROOT/logs/pipeline.log          # generazione, sintesi, accodamento delle run
tail -f ROOT/results/progress.log       # una riga per run MILP finita
ls ROOT/results/running/                # run in corso
```

## Stop e ripresa

| Cosa | Comando | Effetto |
|---|---|---|
| Stop pulito | `touch ROOT/STOP` | non parte nessun nuovo candidato o run MILP; ciò che è in corso finisce. Uscita 3 |
| Stop immediato | `kill -TERM "$(cat ROOT/final_pipeline.pid)"` | JVM e processi MILP vengono terminati; i passi interrotti non lasciano risultati. Uscita 143 |
| Ripresa | lo stesso comando di avvio | il file `STOP` viene rimosso; ciò che è completo viene saltato, il resto rifatto |

Non usare `kill -9` sul processo principale: i processi figli resterebbero attivi.

## Dove finiscono i risultati

Tutto in `CAMPAIGN/<modalità>/` (`full/` o `smoke/`), ignorata da git.

| Percorso | Contenuto |
|---|---|
| `run_manifest.json` | parametri, versioni, SHA-256 di codice e configurazione, macchina; una voce per ogni ripresa |
| `forced/`, `mixed/` | una cartella per candidato: istanza, automi, guardie, supervisori, precedenze, record |
| `campaign_report.md` | istanze richieste e ottenute per base |
| `stage_1_summary.csv` … `stage_4_summary.csv` | riepiloghi per fase |
| `results/results_forced.csv`, `results/results_mixed.csv` | una riga per run MILP (separatore `;`, decimali con la virgola) |
| `results/<famiglia>/<istanza>/` | record JSON delle run (con le traiettorie), log di Gurobi, rilassamenti lineari |
| `logs/` | log della pipeline e delle singole istanze |

Una cartella di risultati va ripresa con la stessa configurazione MILP con cui è stata creata. Per una campagna nuova
usare una cartella `full/` che non esiste.

## Test

Dalla cartella `CAMPAIGN`, con venv, licenza Gurobi e `config/campaign.cfg` che punta a Supremica e Java
(i test usano il file così com'è: modificare le righe `SUPREMICA_HOME`, `JJS`, `JAVA`, oppure lanciare prima lo smoke,
che le scrive):

```bash
python3 -m pytest frameworkConstr/tests -q -p no:cacheprovider
python3 -m pytest pythonCode/tests -q -p no:cacheprovider
python3 -m pytest campaign/tests -q -p no:cacheprovider
```

Una parte dei test esegue Supremica e Gurobi. Alcuni test risultano saltati perché richiedono dati che non fanno
parte del repository: `campaign/tests/test_v5.py` e `campaign/tests/test_v6.py` (un'istanza di una campagna
precedente) e un test di `pythonCode/tests/test_batch.py` (un log di riferimento).
