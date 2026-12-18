using System.Diagnostics;
using System.Text.Json;
using Microsoft.CodeAnalysis.CSharp.Scripting;
using Microsoft.CodeAnalysis.Scripting;

var json = new JsonSerializerOptions(JsonSerializerDefaults.Web);
try
{
    var request = JsonSerializer.Deserialize<ScriptRequest>(Console.In.ReadToEnd(), json)
        ?? throw new InvalidDataException("Missing script request");
    Action<int, string, string?>? notificationCallback = null;
    if (args.Length > 1)
    {
        var notificationLock = new object();
        notificationCallback = (severity, title, message) =>
        {
            string record = JsonSerializer.Serialize(new { severity, title, message }, json);
            lock (notificationLock)
                File.AppendAllText(args[1], record + "\n");
        };
    }
    var globals = new ScriptGlobals(request.Variables, notificationCallback);
    var options = ScriptOptions.Default
        .WithFilePath(Path.GetFullPath("SystemScript.csx"))
        .AddImports("System", "System.Collections.Generic", "System.Diagnostics", "System.IO", "System.Linq", "System.Text", "System.Threading", "System.Threading.Tasks")
        .AddReferences(typeof(Process).Assembly);
    var value = await CSharpScript.EvaluateAsync<object?>(request.Code, options, globals);
    int exitCode = value switch
    {
        bool allowed => allowed ? 1 : 0,
        int number => number,
        _ => 0
    };
    await File.WriteAllTextAsync(args[0], JsonSerializer.Serialize(new { ok = true, value = exitCode }, json));
}
catch (Exception error)
{
    string message = error is CompilationErrorException compilation
        ? string.Join("\n", compilation.Diagnostics.Take(8))
        : error.Message;
    await File.WriteAllTextAsync(args[0], JsonSerializer.Serialize(new { ok = false, error = message }, json));
}

record ScriptRequest(string Code, Dictionary<string, JsonElement> Variables);

public sealed class ScriptGlobals
{
    private readonly Action<int, string, string?>? notificationCallback;
    public Dictionary<string, object?> Vars { get; }
    public ScriptLogger Log { get; } = new();
    public ScriptNotification Notification { get; }

    public ScriptGlobals(Dictionary<string, JsonElement> variables, Action<int, string, string?>? notificationCallback)
    {
        Vars = variables.ToDictionary(pair => pair.Key, pair => Value(pair.Value));
        this.notificationCallback = notificationCallback;
        Notification = new(notificationCallback, Log);
    }

    public void SendNotification(string severity, string title, string? message = null)
    {
        int level = severity.ToLowerInvariant() switch
        {
            "critical" or "error" => 3,
            "warning" => 2,
            _ => 0
        };
        notificationCallback?.Invoke(level, title, message);
    }

    private static object? Value(JsonElement element) => element.ValueKind switch
    {
        JsonValueKind.String => element.GetString(),
        JsonValueKind.Number when element.TryGetInt32(out int number) => number,
        JsonValueKind.Number => element.GetDouble(),
        JsonValueKind.True => true,
        JsonValueKind.False => false,
        JsonValueKind.Object => element.EnumerateObject().ToDictionary(item => item.Name, item => Value(item.Value)),
        JsonValueKind.Array => element.EnumerateArray().Select(Value).ToArray(),
        _ => null
    };
}

public sealed class ScriptNotification(Action<int, string, string?>? notify, ScriptLogger logger)
{
    public void Info(string title, string? message = null) => Send(0, title, message);
    public void Success(string title, string? message = null) => Send(1, title, message);
    public void Warning(string title, string? message = null) => Send(2, title, message);
    public void Error(string title, string? message = null) => Send(3, title, message);

    private void Send(int severity, string title, string? message)
    {
        if (string.IsNullOrWhiteSpace(title))
            logger.Warn("Notification not sent, no title given");
        else if (notify is null)
            logger.Warn("Notifications are not available, notification not sent: " + title);
        else
            notify(severity, title, string.IsNullOrWhiteSpace(message) ? null : message);
    }
}

public sealed class ScriptLogger
{
    public void Info(params object?[] items) => Write("INFO", items);
    public void Warn(params object?[] items) => Write("WARN", items);
    public void Error(params object?[] items) => Write("ERROR", items);
    public void Debug(params object?[] items) => Write("DEBUG", items);

    private static void Write(string level, object?[] items) => Console.WriteLine(level + " " + string.Join(" ", items));
}
