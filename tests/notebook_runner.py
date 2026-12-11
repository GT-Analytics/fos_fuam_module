"""Run the SQL notebooks of FOS modules on DuckDB, without Spark.

The notebooks of the cost-allocation module only use `spark.sql(...)`, `spark.table(...)` and a few
notebookutils calls. `FakeSpark` implements those on top of DuckDB so that the notebooks that are
shipped in src/modules are executed as they are. Differences between Spark SQL and DuckDB that matter
for those notebooks are removed in `translate` (Delta table syntax, ALTER TABLE ADD COLUMNS).
"""

import contextlib
import datetime
import io
import json
import re
from pathlib import Path


class NotebookExit(Exception):
    def __init__(self, value):
        super().__init__(value)
        self.value = value


class Row:
    def __init__(self, columns, values):
        self._columns = list(columns)
        self._values = list(values)

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return self._values[self._columns.index(key)]

    def asDict(self):
        return dict(zip(self._columns, self._values))

    def __repr__(self):
        return f"Row({self.asDict()})"


class FakeDataFrame:
    def __init__(self, columns, rows, spark=None, statement=None):
        self.columns = list(columns)
        self._rows = list(rows)
        self._spark = spark
        self._statement = statement

    def collect(self):
        return [Row(self.columns, row) for row in self._rows]

    def count(self):
        return len(self._rows)

    def limit(self, count):
        return FakeDataFrame(self.columns, self._rows[:count])

    def createOrReplaceTempView(self, name):
        """Spark registers the plan of the DataFrame; here the view is created over the statement that produced it."""
        if self._statement is None:
            raise NotImplementedError("only a DataFrame that comes from spark.sql(...) can become a view")
        self._spark.sql(f"CREATE OR REPLACE TEMP VIEW {name} AS {self._statement}")


class FakeSpark:
    def __init__(self, connection):
        self.connection = connection
        self.statements = []

    @staticmethod
    def translate(statement):
        statement = statement.replace("`", "")
        statement = re.sub(r"\s+USING\s+DELTA\b", "", statement, flags=re.IGNORECASE)
        statement = re.sub(
            r"\bADD\s+COLUMNS\s*\(\s*([^),]+?)\s*\)", r"ADD COLUMN \1", statement, flags=re.IGNORECASE
        )
        return statement

    def sql(self, statement):
        translated = self.translate(statement)
        self.statements.append(translated)
        cursor = self.connection.execute(translated)
        if cursor.description is None:
            return FakeDataFrame([], [])
        return FakeDataFrame([d[0] for d in cursor.description], cursor.fetchall(), self, translated)

    def table(self, name):
        return self.sql(f"SELECT * FROM {name}")


class _Notebook:
    @staticmethod
    def exit(value=""):
        raise NotebookExit(value)


class FakeNotebookUtils:
    notebook = _Notebook()


def fixed_date(today):
    class FixedDate(datetime.date):
        @classmethod
        def today(cls):
            return today

    return FixedDate


class NotebookRunner:
    """Executes the code cells of a Fabric notebook in one namespace."""

    def __init__(self, path, spark):
        self.path = Path(path)
        self.spark = spark
        self.cells = json.loads(self.path.read_text(encoding="utf-8"))["cells"]

    def source(self, index):
        return "".join(self.cells[index]["source"])

    def find(self, text):
        """Index of the first cell whose source contains the text."""
        for index in range(len(self.cells)):
            if text in self.source(index):
                return index
        raise LookupError(text)

    def run(self, overrides=None, today=None, stop_before=None, start_after=None, namespace=None):
        """Run the cells; returns (namespace, exit value or None).

        overrides replace the parameter cell like a pipeline would, today fixes date.today(),
        stop_before stops before the first cell containing the text, start_after continues a run
        with the namespace of the previous one. What the notebook prints is kept in `output`.
        """
        ns = namespace if namespace is not None else {
            "spark": self.spark,
            "notebookutils": FakeNotebookUtils(),
            "display": lambda *args, **kwargs: None,
        }
        first = (self.find(start_after) + 1) if start_after else 0
        last = self.find(stop_before) if stop_before else len(self.cells)
        exit_value = None
        buffer = io.StringIO()
        try:
            with contextlib.redirect_stdout(buffer):
                for index in range(first, last):
                    cell = self.cells[index]
                    if cell["cell_type"] != "code":
                        continue
                    source = self.source(index)
                    if source.lstrip().startswith("%"):
                        continue
                    try:
                        exec(compile(source, f"{self.path.parent.name}[cell {index}]", "exec"), ns)
                    except NotebookExit as stop:
                        exit_value = stop.value
                        break
                    if today is not None and "date" in ns and ns["date"] is datetime.date:
                        ns["date"] = fixed_date(today)
                    if "parameters" in cell.get("metadata", {}).get("tags", []) and overrides:
                        ns.update(overrides)
        finally:
            self.output = buffer.getvalue()
        return ns, exit_value
