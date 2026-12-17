# Local engines for the Cost Allocation module (optional)

The repository tests run the notebooks of the Cost Allocation module on DuckDB and check the semantic model's files. These two tools go one step further and run the **same shipped files** on the engines that Fabric uses. They need software that the CI does not have, so they are **not** part of `python -m unittest discover` (no file here is named `test_*.py`). Results and limits: [Validation](../../docs/modules/cost-allocation/Validation.md).

| Tool | What it proves | Needs |
|---|---|---|
| [`spark_differential.py`](spark_differential.py) | The SQL of the Init and Load notebooks gives the same rows on Spark 3.5 + Delta 3.2 (Fabric Runtime 1.3) as on DuckDB | Java 8, 11 or 17, PySpark, Delta |
| [`dax/`](dax) | The measures of the semantic model evaluate as documented (currencies, previous month, blank handling, formats) | .NET 8 SDK, Windows, Power BI Desktop |

Everything uses synthetic data only.

## Spark and Delta

Prerequisites: `pip install pyspark==3.5.3 delta-spark==3.2.1 duckdb pandas pyarrow pyyaml`. On Windows, Spark needs the Hadoop native helpers (`winutils.exe` and `hadoop.dll` of Hadoop 3.3.x in `%HADOOP_HOME%\bin`). The first run downloads the Delta jars. A load takes about two minutes on this tiny data, mostly Delta commits.

From the repository root:

```powershell
python tests/local_engines/spark_differential.py reference
python tests/local_engines/spark_differential.py tests HardeningTests.test_a_gap_that_is_filled_later_inside_the_published_history_is_found
python tests/local_engines/spark_differential.py seeds 3 7
```

Every world of `tests/test_cost_allocation_logic.py` is built on both engines, the notebooks run on both, and every table of the schema `allocation` is compared row by row, together with the JSON summary of the run. Any difference fails the run. See the docstring of the script for details and for what it cannot show (the Fabric runtime itself, volume, concurrency).

## DAX on a local Analysis Services engine

The semantic model is a Direct Lake model and needs OneLake. The harness loads the TMDL folder with the Tabular Object Model, turns every table into an inline table that holds the rows the notebooks produced on a synthetic world (an Import copy), and runs DAX and MDX queries on a private local engine. The measures, relationships, hierarchy and dynamic format strings are the ones of the shipped files. Power BI itself is not run.

Prerequisites: Windows, the .NET 8 SDK, and Power BI Desktop (its `msmdsrv.exe` is the engine). The start script reads the `msmdsrv.ini` of a Power BI Report Server installation as a template, which is an unsupported local procedure: pass `-Engine` and `-IniTemplate` if your files are elsewhere.

From the repository root:

```powershell
dotnet build -c Release tests/local_engines/dax
powershell -File tests/local_engines/dax/start_engine.ps1          # prints the PID of the engine
python tests/local_engines/dax/dax_run.py                          # every scenario, or name some: reference two_currencies
Stop-Process -Id <PID>                                             # stop the engine
```

`dax_run.py` builds the synthetic worlds with the helpers of the logic tests, so it also checks that the shipped notebooks produce tables that the shipped model can read. The port is `DAX_ENGINE_PORT` (default 52731). Output goes to stdout; the intermediate JSON files go to `dax/data/` (git-ignored).
