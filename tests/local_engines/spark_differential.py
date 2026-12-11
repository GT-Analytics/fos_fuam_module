"""Run the Cost Allocation notebooks on a real Spark with Delta and compare every output table with the DuckDB run.

Optional local step. It is not part of the repository test suite (the file name does not match test_*.py): a load takes
about a minute on Spark. It proves that the SQL of the notebooks, which the repository tests run on DuckDB, gives the
same rows on Spark and Delta, the engines of Fabric Runtime 1.3.

For every synthetic world of tests/test_cost_allocation_logic.py:

* the source tables are created on both engines with the same rows, and every later write of the test goes to both;
* the Init and the Load notebooks run on both (NotebookRunner gets the real `spark` session instead of FakeSpark; the only
  rewrite is that the prefix `FOS_Lakehouse.` is removed, a local Spark has one catalog);
* after every run, every table of the schema `allocation` is compared row by row (amounts with a tolerance, timestamps and run
  ids ignored), together with the JSON summary that the notebook returns.

Requirements: Java 8, 11 or 17, and `pip install pyspark==3.5.3 delta-spark==3.2.1 duckdb pandas pyarrow pyyaml`.
On Windows, Spark needs the Hadoop native helpers for its local file system: put winutils.exe and hadoop.dll of Hadoop 3.3.x
in %HADOOP_HOME%\\bin. The first run downloads the Delta jars (Maven Central).

Usage (from the repository root):

    python tests/local_engines/spark_differential.py reference
    python tests/local_engines/spark_differential.py tests HardeningTests.test_a_gap_that_is_filled_later_inside_the_published_history_is_found
    python tests/local_engines/spark_differential.py seeds 3 7

`tests` runs tests of tests/test_cost_allocation_logic.py (ClassName.test_name) with the Spark mirror. Only tests that load through
`world.load()` can be mirrored: a test that drives NotebookRunner by hand on `world.spark` is not.
"""

import datetime
import decimal
import json
import math
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
os.environ["PYSPARK_PYTHON"] = sys.executable
os.environ["PYSPARK_DRIVER_PYTHON"] = sys.executable

import tests.test_cost_allocation_logic as T  # noqa: E402
from tests.notebook_runner import NotebookRunner  # noqa: E402

SESSION = None
TIMINGS = []
IGNORED_COLUMNS = {"RunId"}


def make_session(warehouse):
    from delta import configure_spark_with_delta_pip
    from pyspark.sql import SparkSession

    builder = (
        SparkSession.builder.master("local[2]")
        .appName("fos-cost-allocation-differential")
        .config("spark.sql.extensions", "io.delta.sql.DeltaSparkSessionExtension")
        .config("spark.sql.catalog.spark_catalog", "org.apache.spark.sql.delta.catalog.DeltaCatalog")
        .config("spark.sql.warehouse.dir", Path(warehouse).as_uri())
        .config("spark.sql.session.timeZone", "UTC")
        # tiny tables: fewer partitions and no statistics make the Delta commits much faster
        .config("spark.ui.enabled", "false")
        .config("spark.sql.shuffle.partitions", "2")
        .config("spark.default.parallelism", "2")
        .config("spark.sql.adaptive.enabled", "false")
        .config("spark.databricks.delta.snapshotPartitions", "2")
        .config("spark.databricks.delta.stats.collect", "false")
        .config("spark.databricks.delta.properties.defaults.checkpointInterval", "1000")
        .config("spark.driver.host", "127.0.0.1")
        .config("spark.driver.bindAddress", "127.0.0.1")
    )
    session = configure_spark_with_delta_pip(builder).getOrCreate()
    session.sparkContext.setLogLevel("ERROR")
    return session


def literal(value):
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, decimal.Decimal):
        return str(value)
    if isinstance(value, datetime.datetime):
        return f"TIMESTAMP'{value.isoformat(sep=' ')}'"
    if isinstance(value, datetime.date):
        return f"DATE'{value.isoformat()}'"
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


def render(sql, params):
    """Replace the ? placeholders of a DuckDB statement with literals."""
    if not params:
        return sql
    parts = sql.split("?")
    if len(parts) - 1 != len(params):
        raise ValueError(f"{len(parts) - 1} placeholders for {len(params)} parameters: {sql}")
    return "".join(part + (literal(params[i]) if i < len(params) else "") for i, part in enumerate(parts))


class SparkAdapter:
    """What the notebooks see as `spark`: the real session, without the lakehouse prefix of the table names."""

    def __init__(self, session):
        self.session = session

    @staticmethod
    def rewrite(statement):
        return re.sub(r"\bFOS_Lakehouse\.", "", statement)

    def sql(self, statement):
        return self.session.sql(self.rewrite(statement))

    def table(self, name):
        return self.session.table(self.rewrite(name))


class MirrorConnection:
    """DuckDB connection whose writes are replayed on Spark (the test worlds are built through it)."""

    WRITE = re.compile(r"^\s*(INSERT|UPDATE|DELETE|MERGE|ALTER|DROP|TRUNCATE)\b", re.IGNORECASE)

    def __init__(self, duck, adapter):
        self.duck = duck
        self.adapter = adapter

    def execute(self, sql, params=None):
        result = self.duck.execute(sql, params) if params is not None else self.duck.execute(sql)
        if self.WRITE.match(sql):
            self.adapter.sql(render(sql, params))
        return result

    def __getattr__(self, name):
        return getattr(self.duck, name)


def reset_spark(session):
    session.sql("USE default")
    for schema in ("allocation", "adm", "capacity_metrics", "cost"):
        session.sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    for schema in ("adm", "capacity_metrics", "cost"):
        session.sql(f"CREATE SCHEMA {schema}")


def duck_rows(duck, table):
    cursor = duck.execute(f"SELECT * FROM {table}")
    return [d[0] for d in cursor.description], cursor.fetchall()


def spark_rows(session, table):
    frame = session.sql(f"SELECT * FROM {table}")
    return list(frame.columns), [tuple(row) for row in frame.collect()]


def is_number(value):
    return isinstance(value, (float, decimal.Decimal)) and not isinstance(value, bool)


def compare_rows(table, left_columns, left_rows, right_columns, right_rows, tolerance=1e-6):
    """Differences between the rows of DuckDB (left) and Spark (right); timestamps and run ids are ignored."""
    if [c.lower() for c in left_columns] != [c.lower() for c in right_columns]:
        return [f"{table}: columns differ\n  duckdb: {left_columns}\n  spark : {right_columns}"]
    keep = []
    for index, column in enumerate(left_columns):
        values = [r[index] for r in left_rows] + [r[index] for r in right_rows]
        if column in IGNORED_COLUMNS or any(isinstance(v, datetime.datetime) for v in values):
            continue
        keep.append(index)
    kinds = {i: "number" if any(is_number(r[i]) for r in left_rows + right_rows) else "key" for i in keep}
    key_columns = [i for i in keep if kinds[i] == "key"]

    def sort_key(row):
        return tuple((row[i] is None, str(row[i])) for i in key_columns)

    left, right = sorted(left_rows, key=sort_key), sorted(right_rows, key=sort_key)
    problems = []
    if len(left) != len(right):
        problems.append(f"{table}: {len(left)} rows on duckdb, {len(right)} rows on spark")
    for position, (a, b) in enumerate(zip(left, right)):
        for index in keep:
            x, y = a[index], b[index]
            if kinds[index] == "number":
                same = (x is None and y is None) or (
                    x is not None and y is not None and math.isclose(float(x), float(y), rel_tol=1e-9, abs_tol=tolerance)
                )
            else:
                same = x == y or (x is not None and y is not None and str(x) == str(y))
            if not same:
                problems.append(f"{table} row {position} column {left_columns[index]}: duckdb={x!r} spark={y!r}")
                if len(problems) > 12:
                    return problems
    return problems


class SparkMirrorWorld(T.AllocationWorld):
    """AllocationWorld whose source tables, configuration writes and notebook runs happen on both engines."""

    def __init__(self):
        super().__init__()
        self.duck = self.con
        self.adapter = SparkAdapter(SESSION)
        reset_spark(SESSION)
        for table, columns in T.SOURCE_TABLES.items():
            ddl = ", ".join(f"{name} {datatype}" for name, datatype in columns.items())
            SESSION.sql(f"CREATE TABLE {table} ({ddl}) USING DELTA")
        # the rows that AllocationWorld.__init__ inserted before the mirror existed
        _, rows = duck_rows(self.duck, "cost.meters")
        values = ", ".join("(" + ", ".join(literal(v) for v in row) + ")" for row in rows)
        SESSION.sql(f"INSERT INTO cost.meters VALUES {values}")
        self.con = MirrorConnection(self.duck, self.adapter)

    def run_on_spark(self, path, overrides=None, today=None):
        started = time.time()
        _, exit_value = NotebookRunner(path, self.adapter).run(overrides=overrides, today=today)
        TIMINGS.append((Path(path).parent.name, round(time.time() - started, 1)))
        return json.loads(exit_value) if exit_value else None

    def compare(self, label):
        problems = []
        duck_tables = sorted(
            r[0] for r in self.duck.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'allocation' AND table_catalog = 'FOS_Lakehouse'"
            ).fetchall()
        )
        # SHOW TABLES also lists the temporary views of the session (with an empty namespace)
        spark_tables = sorted(r["tableName"] for r in SESSION.sql("SHOW TABLES IN allocation").collect() if r["namespace"] == "allocation")
        if duck_tables != spark_tables:
            problems.append(f"table sets differ: duckdb-only={sorted(set(duck_tables) - set(spark_tables))} spark-only={sorted(set(spark_tables) - set(duck_tables))}")
        for table in sorted(set(duck_tables) & set(spark_tables)):
            left_columns, left_rows = duck_rows(self.duck, f"allocation.{table}")
            right_columns, right_rows = spark_rows(SESSION, f"allocation.{table}")
            problems += compare_rows(f"allocation.{table}", left_columns, left_rows, right_columns, right_rows)
        if problems:
            raise AssertionError(f"[{label}] spark differs from duckdb:\n" + "\n".join(problems))

    def init(self):
        super().init()
        self.run_on_spark(T.INIT_NOTEBOOK)
        self.compare("after init")

    def load(self, reload_days=0, today=None, **overrides):
        duck_summary = super().load(reload_days, today, **overrides)
        spark_summary = self.run_on_spark(T.LOAD_NOTEBOOK, overrides={"reload_days": reload_days, **overrides}, today=today or T.TODAY)
        differences = {
            k: ((duck_summary or {}).get(k), (spark_summary or {}).get(k))
            for k in set(duck_summary or {}) | set(spark_summary or {})
            if (duck_summary or {}).get(k) != (spark_summary or {}).get(k)
        }
        if differences:
            raise AssertionError(f"notebook exit summaries differ (duckdb, spark): {differences}")
        self.compare("after load")
        return duck_summary


def build_suite(mode, args):
    suite = unittest.TestSuite()
    if mode == "reference":
        class Reference(unittest.TestCase):
            def test_reference_world(self):
                print("summary:", json.dumps(T.shared_capacity_world().load()), flush=True)

        suite.addTest(Reference("test_reference_world"))
    elif mode == "seeds":
        class Seeds(unittest.TestCase):
            def test_seeds(self):
                builder = T.RandomizedWorldTests("test_the_notebook_matches_an_independent_computation_on_random_worlds")
                for seed in map(int, args):
                    with self.subTest(seed=seed):
                        builder.build(seed)[0].load()

        suite.addTest(Seeds("test_seeds"))
    elif mode == "tests":
        for name in args:
            class_name, method = name.split(".")
            suite.addTest(getattr(T, class_name)(method))
    else:
        raise SystemExit(__doc__)
    return suite


def main(argv):
    global SESSION
    if not argv:
        raise SystemExit(__doc__)
    mode, args = argv[0], argv[1:]
    warehouse = tempfile.mkdtemp(prefix="fos-spark-warehouse-")
    try:
        SESSION = make_session(warehouse)
        print("spark", SESSION.version, flush=True)
        T.AllocationWorld = SparkMirrorWorld  # every world of the tests is now built on both engines
        result = unittest.TextTestRunner(verbosity=2).run(build_suite(mode, args))
        print("timings (notebook, seconds):", TIMINGS, flush=True)
        SESSION.stop()
        return 0 if result.wasSuccessful() else 1
    finally:
        shutil.rmtree(warehouse, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
