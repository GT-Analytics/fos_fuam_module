using System.Globalization;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.AnalysisServices.AdomdClient;
using Microsoft.AnalysisServices.Tabular;

// Local DAX harness of the Cost Allocation semantic model (optional, not part of the repository tests).
// dax_check <port> <definition folder> <data.json> <queries.json> [--keep]
// Loads the TMDL model into a local Analysis Services engine as an Import model: every Direct Lake partition is
// replaced by an inline table with the rows of data.json (keyed by lakehouse table name), then runs the queries
// of queries.json ({"name": ..., "dax": ...} or {"name": ..., "mdx": ...}) and prints the results.
internal static class Program
{
    private static int Main(string[] args)
    {
        Console.OutputEncoding = new UTF8Encoding(false);
        if (args.Length >= 4 && args[1] == "--probe")
        {
            return Probe(int.Parse(args[0]), args[2], args[3]);
        }

        int port = int.Parse(args[0]);
        string definition = args[1];
        JsonElement data = JsonDocument.Parse(File.ReadAllText(args[2])).RootElement;
        JsonElement queries = JsonDocument.Parse(File.ReadAllText(args[3])).RootElement;
        bool keep = args.Contains("--keep");

        using var server = new Server();
        server.Connect($"Data Source=localhost:{port}");

        Database db = TmdlSerializer.DeserializeDatabaseFromFolder(definition);
        db.Name = db.ID = "alloc_model";
        db = ToImport(db, data);
        db.Name = db.ID = "alloc_" + Guid.NewGuid().ToString("N").Substring(0, 8);

        try
        {
            server.Databases.Add(db);
            db.Update(Microsoft.AnalysisServices.UpdateOptions.ExpandFull);
            db.Model.RequestRefresh(RefreshType.Full);
            db.Model.SaveChanges();
        }
        catch (Exception ex)
        {
            Console.WriteLine("DEPLOY/REFRESH ERROR: " + ex.Message);
            return 2;
        }

        int failures = 0;
        using (var connection = new AdomdConnection($"Data Source=localhost:{port};Initial Catalog={db.Name}"))
        {
            connection.Open();
            foreach (JsonElement query in queries.EnumerateArray())
            {
                string name = query.GetProperty("name").GetString();
                Console.WriteLine("=== " + name);
                try
                {
                    if (query.TryGetProperty("mdx", out JsonElement mdx))
                    {
                        using var mdxCommand = new AdomdCommand(mdx.GetString(), connection);
                        CellSet cells = mdxCommand.ExecuteCellSet();
                        var columnPositions = cells.Axes[0].Positions.Cast<Position>().ToList();
                        var rowPositions = cells.Axes.Count > 1 ? cells.Axes[1].Positions.Cast<Position>().ToList() : null;
                        Console.WriteLine("(rows) | " + string.Join(" | ", columnPositions.Select(p => p.Members[0].Caption)));
                        int rowCount = rowPositions?.Count ?? 1;
                        for (int r = 0; r < rowCount; r++)
                        {
                            var shown = new List<string>();
                            for (int c = 0; c < columnPositions.Count; c++)
                            {
                                Cell cell = rowPositions == null ? cells.Cells[c] : cells.Cells[c, r];
                                string format = "";
                                try { format = Convert.ToString(cell.CellProperties["FORMAT_STRING"].Value); } catch { }
                                shown.Add(cell.Value == null ? "(blank)" : cell.FormattedValue + (format.Length > 0 ? "  {" + format + "}" : ""));
                            }

                            Console.WriteLine((rowPositions == null ? "-" : rowPositions[r].Members[0].Caption) + " | " + string.Join(" | ", shown));
                        }

                        continue;
                    }

                    string dax = query.GetProperty("dax").GetString();
                    using var command = new AdomdCommand(dax, connection);
                    using AdomdDataReader reader = command.ExecuteReader();
                    var names = Enumerable.Range(0, reader.FieldCount).Select(reader.GetName).ToList();
                    Console.WriteLine(string.Join(" | ", names));
                    while (reader.Read())
                    {
                        Console.WriteLine(string.Join(" | ", Enumerable.Range(0, reader.FieldCount).Select(i => Show(reader.GetValue(i)))));
                    }
                }
                catch (Exception ex)
                {
                    failures++;
                    Console.WriteLine("ERROR: " + ex.Message.Replace("\n", " "));
                }
            }
        }

        if (!keep)
        {
            db.Drop();
        }

        return failures == 0 ? 0 : 1;
    }

    private static int Probe(int port, string jsonPath, string dax)
    {
        using var server = new Server();
        server.Connect($"Data Source=localhost:{port}");
        Database db = Microsoft.AnalysisServices.Tabular.JsonSerializer.DeserializeDatabase(File.ReadAllText(jsonPath));
        db.Name = db.ID = "probe_" + Guid.NewGuid().ToString("N").Substring(0, 8);
        try
        {
            server.Databases.Add(db);
            db.Update(Microsoft.AnalysisServices.UpdateOptions.ExpandFull);
            Console.WriteLine("deployed");
            db.Model.RequestRefresh(RefreshType.Full);
            db.Model.SaveChanges();
            Console.WriteLine("refreshed");
            using var connection = new AdomdConnection($"Data Source=localhost:{port};Initial Catalog={db.Name}");
            connection.Open();
            using var command = new AdomdCommand(dax, connection);
            using AdomdDataReader reader = command.ExecuteReader();
            while (reader.Read())
            {
                Console.WriteLine(string.Join(" | ", Enumerable.Range(0, reader.FieldCount).Select(i => Show(reader.GetValue(i)))));
            }

            return 0;
        }
        catch (Exception ex)
        {
            Console.WriteLine("PROBE ERROR: " + ex.Message.Replace("\n", " "));
            return 1;
        }
        finally
        {
            try { db.Drop(); } catch { }
        }
    }

    private static string Show(object value)
    {
        if (value == null || value is DBNull)
        {
            return "(blank)";
        }

        return value switch
        {
            double d => d.ToString("0.########", CultureInfo.InvariantCulture),
            decimal m => m.ToString("0.########", CultureInfo.InvariantCulture),
            DateTime t => t.ToString("yyyy-MM-dd HH:mm:ss", CultureInfo.InvariantCulture),
            _ => Convert.ToString(value, CultureInfo.InvariantCulture),
        };
    }

    private static Database ToImport(Database db, JsonElement data)
    {
        // The local engine cannot run M (no mashup host): every table becomes a calculated table (DATATABLE) with the rows of the data.
        string json = Microsoft.AnalysisServices.Tabular.JsonSerializer.SerializeDatabase(db);
        JsonNode root = JsonNode.Parse(json);
        JsonObject model = root["model"].AsObject();
        model.Remove("expressions");
        model.Remove("defaultMode");
        foreach (JsonNode tableNode in model["tables"].AsArray())
        {
            string entity = tableNode["partitions"].AsArray()[0]["source"]["entityName"].GetValue<string>();
            JsonElement tableData = data.GetProperty(entity);
            var sourceNames = tableData.GetProperty("columns").EnumerateArray().Select(c => c.GetString()).ToList();
            var columns = new List<(string Name, string DataType, int Index)>();
            foreach (JsonNode column in tableNode["columns"].AsArray())
            {
                string name = column["name"].GetValue<string>();
                string source = column["sourceColumn"].GetValue<string>();
                int index = sourceNames.IndexOf(source);
                if (index < 0)
                {
                    throw new InvalidOperationException($"Table {tableNode["name"]}: column {source} is missing in the data");
                }

                columns.Add((name, column["dataType"].GetValue<string>(), index));
                JsonObject columnObject = column.AsObject();
                columnObject["type"] = "calculatedTableColumn";
                columnObject["isNameInferred"] = true;
                columnObject["sourceColumn"] = $"[{name}]";
                columnObject.Remove("sourceProviderType");
            }

            tableNode["partitions"] = new JsonArray
            {
                new JsonObject
                {
                    ["name"] = tableNode["name"].GetValue<string>(),
                    ["source"] = new JsonObject { ["type"] = "calculated", ["expression"] = BuildDataTable(columns, tableData.GetProperty("rows")) },
                },
            };
        }

        return Microsoft.AnalysisServices.Tabular.JsonSerializer.DeserializeDatabase(root.ToJsonString());
    }

    private static string BuildDataTable(List<(string Name, string DataType, int Index)> columns, JsonElement rows)
    {
        var header = string.Join(", ", columns.Select(c => $"\"{c.Name}\", {DaxType(c.DataType)}"));
        var body = new List<string>();
        foreach (JsonElement row in rows.EnumerateArray())
        {
            var cells = row.EnumerateArray().ToList();
            body.Add("{" + string.Join(", ", columns.Select(c => DaxLiteral(cells[c.Index], c.DataType))) + "}");
        }

        if (body.Count == 0)
        {
            // DATATABLE needs one row: a blank row that is filtered out gives an empty table
            string blanks = string.Join(", ", columns.Select(_ => "BLANK()"));
            return $"FILTER(DATATABLE({header}, {{{{{blanks}}}}}), FALSE())";
        }

        return $"DATATABLE({header}, {{{string.Join(", ", body)}}})";
    }

    private static string DaxType(string type) => type switch
    {
        "string" => "STRING",
        "int64" => "INTEGER",
        "double" => "DOUBLE",
        "dateTime" => "DATETIME",
        "boolean" => "BOOLEAN",
        "decimal" => "CURRENCY",
        _ => throw new NotSupportedException(type),
    };

    private static string DaxLiteral(JsonElement value, string type)
    {
        switch (value.ValueKind)
        {
            case JsonValueKind.Null:
                return "BLANK()";
            case JsonValueKind.True:
                return "TRUE";
            case JsonValueKind.False:
                return "FALSE";
            case JsonValueKind.Number:
                return type == "int64"
                    ? value.GetInt64().ToString(CultureInfo.InvariantCulture)
                    : value.GetDouble().ToString("R", CultureInfo.InvariantCulture);
            default:
                return "\"" + value.GetString().Replace("\"", "\"\"") + "\"";
        }
    }
}
