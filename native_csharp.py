"""Run installed C# function bodies with the worker's .NET 10 SDK."""
from itertools import islice
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

from native_docker import host_workspace

PROJECT = """<Project Sdk="Microsoft.NET.Sdk">
<PropertyGroup><OutputType>Exe</OutputType><TargetFramework>net10.0</TargetFramework>
<ImplicitUsings>enable</ImplicitUsings></PropertyGroup></Project>"""

HOST = ("""
using Noctiflux.Scripting;
using System.IO.Compression;
using Noctiflux.Scripting.Models;
using System.Diagnostics;
using System.Globalization;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;

var options = new JsonSerializerOptions { IncludeFields = true };
var identities = JsonSerializer.Deserialize<RunIdentities>(File.ReadAllText(args[13]));
string ChildPath(string parent, string key) => parent + "/" + key.Replace("~", "~0").Replace("/", "~1");
object ReadValue(JsonElement item, string path) => item.ValueKind switch {
    JsonValueKind.Object => item.EnumerateObject().ToDictionary(p => p.Name, p => ReadValue(p.Value, ChildPath(path, p.Name))),
    JsonValueKind.Array => item.EnumerateArray().Select((v,i) => ReadValue(v, ChildPath(path, i.ToString()))).ToArray(),
    JsonValueKind.String when identities.NumericTypes.GetValueOrDefault(path) == "timespan" => (object)TimeSpan.ParseExact(item.GetString(), "c", CultureInfo.InvariantCulture),
    JsonValueKind.String => item.GetString(),
    JsonValueKind.Number when identities.NumericTypes.GetValueOrDefault(path) == "float" => (object)item.GetSingle(),
    JsonValueKind.Number when identities.NumericTypes.GetValueOrDefault(path) == "long" => (object)item.GetInt64(),
    JsonValueKind.Number when identities.NumericTypes.GetValueOrDefault(path) == "double" => (object)item.GetDouble(),
    JsonValueKind.Number when item.TryGetInt32(out var i) => i,
    JsonValueKind.Number when item.TryGetInt64(out var n) => n,
    JsonValueKind.Number => item.GetDouble(),
    JsonValueKind.True => true, JsonValueKind.False => false, _ => null
};
var variableStore = (Dictionary<string, object>)ReadValue(JsonDocument.Parse(File.ReadAllText(args[0])).RootElement, "");
var Log = new JobLog(args[3]);
var Job = new JobContext(variableStore, Log, args[5], args[6], args[7], variableStore.GetValueOrDefault("libraryFile.RelativePath") as string, args[8],
                              long.Parse(args[9]), long.Parse(args[10]), args[11] == "1", args[12] == "1");
var Vars = new JobVariables(variableStore);
var reportProgress = args[14] == "1";
Job.PartPercentageUpdate = value => {
    if (reportProgress && float.IsFinite(value) && value >= 0 && value <= 100)
        Log.Emit(new { progress = value });
};
Job.AdditionalInfoRecorder = (name, value, steps, expiry) => {
    if (args[15] != "1" || name == null) return;
    bool timeSpan = value is TimeSpan;
    if (value is TimeSpan duration) value = duration.TotalSeconds;
    Log.Emit(new { stepInfo = name, value, timeSpan, steps, expiry = expiry?.TotalSeconds });
};
Job.StatisticRecorderRunningTotals = (name, value) => {
    if (args[4] == "1" && !string.IsNullOrWhiteSpace(name) && !string.IsNullOrWhiteSpace(value))
        Log.Emit(new { statistic = "record-running-total", name, value });
};
Job.StatisticRecorderAverage = (name, value) => {
    if (args[4] == "1" && !string.IsNullOrWhiteSpace(name))
        Log.Emit(new { statistic = "record-average", name, value });
};
Job.ThumbnailSet = identities.ThumbnailSet;
Dictionary<string,object> ReadDictionary(JsonElement? element, string path) =>
    element is JsonElement value ? (Dictionary<string,object>)ReadValue(value, path) : null;
foreach (var pair in identities.MetadataTypes) identities.NumericTypes[pair.Key] = pair.Value;
var originalMetadata = ReadDictionary(identities.OriginalMetadata, "original");
Job.RestoreMetadata(originalMetadata,
    identities.MetadataFromOriginal ? originalMetadata : ReadDictionary(identities.Metadata, "current"));
if (identities.Parameters.HasValue) Job.Parameters = ReadDictionary(identities.Parameters, "parameters");
Job.ImageEncoder = identities.ImageEncoder;
Job.ArchiveHelper = new Noctiflux.Scripting.Tools.ArchiveHelper(Log, identities.ArchiveLister);
Job.IsDocker = identities.IsDocker;
Job.IsRemote = identities.IsRemote;
Job.StringHelper.Silent = identities.StringHelperSilent;
Job.IsWindows = identities.IsWindows;
Job.IsLinux = identities.IsLinux;
Job.IsArm = identities.IsArm;
Job.IsMac = identities.IsMac;
Job.LogImageActual = Job.WriteLogImage;
Job.SetThumbnailActual = image => { if (args[4] == "1") Log.Emit(new { thumbnail = image }); };
Job.RunnerUid = identities.RunnerUid;
foreach (var line in identities.PreviousLog) Log.History.AppendLine(line);
Job.LogContainsActual = text => new Noctiflux.Scripting.Tools.StringHelper(null).Matches(text, Log.History.ToString());
Job.StartedAtUtc = new DateTime(identities.StartedAtUtcTicks, DateTimeKind.Utc);
Job.Agent = identities.Agent;
string NormalizePlugin(string name) => Regex.Replace(name.ToLower(), "[^a-z]", "");
var installedPlugins = identities.PluginNames.Select(NormalizePlugin).ToHashSet();
Job.HasPluginActual = name => installedPlugins.Contains(NormalizePlugin(name));
Job.Library = identities.Library;
Job.LibraryPath = identities.LibraryPath;
Job.LibraryOutput = identities.LibraryOutput;
Job.LibraryExtensions = identities.LibraryExtensions;
var configuredVariables = JsonSerializer.Deserialize<Dictionary<string, string>>(
    Environment.GetEnvironmentVariable("NOCTIFLUX_CONFIG_VARIABLES") ?? "{}") ?? new();
var mappings = identities.AgentMappings ?? JsonSerializer.Deserialize<List<KeyValuePair<string,string>>>(
    Environment.GetEnvironmentVariable("NOCTIFLUX_AGENT_MAPPINGS") ?? "[]") ?? new();
string ReplacePrefix(string path, string prefix, string target) =>
    Regex.Replace(path, "^" + Regex.Escape(prefix), target, RegexOptions.IgnoreCase);
Job.PathMapper = path => {
    if (string.IsNullOrEmpty(path)) return "";
    if (mappings.Count == 0) return path;
    path = path.Replace((char)92, '/');
    foreach (var pair in mappings)
        if (!string.IsNullOrEmpty(pair.Key) && !string.IsNullOrEmpty(pair.Value))
            path = ReplacePrefix(path, pair.Key.Replace((char)92, '/'), pair.Value.Replace((char)92, '/'));
    path = path.Replace('/', Path.DirectorySeparatorChar);
    return path.StartsWith("//") ? path.Replace('/', (char)92) : path;
};
Job.PathUnMapper = path => {
    if (string.IsNullOrEmpty(path)) return "";
    foreach (var pair in mappings) {
        if (string.IsNullOrEmpty(pair.Key) || string.IsNullOrEmpty(pair.Value)) continue;
        path = ReplacePrefix(path, pair.Value, pair.Key);
        path = ReplacePrefix(path, pair.Value.Replace((char)92, '/'), pair.Key);
        path = ReplacePrefix(path, pair.Value.Replace('/', (char)92), pair.Key);
    }
    var slash = path.IndexOf('/');
    var backslash = path.IndexOf((char)92);
    if (slash >= 0 && backslash >= 0)
        path = slash < backslash ? path.Replace((char)92, '/') : path.Replace('/', (char)92);
    return path;
};
Job.GetToolPathActual = name => {
    var entry = Job.Variables.FirstOrDefault(pair => pair.Key.ToLowerInvariant() == name.ToLowerInvariant());
    var value = entry.Value as string;
    if (value != null) Log.Info($"ToolPathVariable '{name}' = '{value}'");
    if (string.IsNullOrEmpty(value)) {
        value = configuredVariables.FirstOrDefault(pair =>
            pair.Key.Equals(name, StringComparison.InvariantCultureIgnoreCase)).Value;
        if (string.IsNullOrWhiteSpace(value)) return value;
    }
    value = Job.MapPath(value);
    Log.Info($"Tool '{name}' variable = '{value}'");
    return value;
};
var pluginSettings = JsonSerializer.Deserialize<Dictionary<string,string>>(
    Environment.GetEnvironmentVariable("NOCTIFLUX_PLUGIN_SETTINGS") ?? "{}") ?? new();
Job.GetPluginSettingsJson = name => pluginSettings.GetValueOrDefault(name);
var configuredTags = JsonSerializer.Deserialize<Dictionary<Guid,string>>(
    Environment.GetEnvironmentVariable("NOCTIFLUX_CONFIG_TAGS") ?? "{}") ?? new();
int ApplyTags(Guid[] tags, bool replace) {
    if (args[4] == "1") Log.Emit(new { tags, replace });
    return tags.Length;
}
Job.SetTagsFunction = (tags, replace) => ApplyTags(tags.Where(configuredTags.ContainsKey).ToArray(), replace);
Job.SetTagsByNameFunction = (names, replace) => ApplyTags(names.Select(name =>
    configuredTags.FirstOrDefault(pair => string.Equals(pair.Value, name, StringComparison.InvariantCultureIgnoreCase)).Key
).ToArray(), replace);
Job.GetPropertyActual = name => identities.FileProperties.GetValueOrDefault(name);
Job.SetPropertyActual = (name, value) => {
    if (string.IsNullOrWhiteSpace(name)) return;
    bool remove = string.IsNullOrWhiteSpace(value);
    Log.Info((remove ? "Removing" : "Setting") + " file property: " + name + " => " + value);
    if (remove) identities.FileProperties.Remove(name);
    else identities.FileProperties[name] = value;
    if (args[4] == "1") Log.Emit(new { propertyName = name, value = remove ? null : value });
};
Job.SetTraitsActual = traits => {
    Log.Info("Setting file traits: " + string.Join(", ", traits));
    if (args[4] == "1") Log.Emit(new { traits });
};
Job.SetMetaReferenceActual = (metaId, metaIdAdditional, metadata) => {
    Log.Info("Setting Meta reference");
    if (args[4] == "1") Log.Emit(new { metaReference = new { metaId, metaIdAdditional, metadata } });
};
Job.MimeTypeUpdater = mimeType => { if (args[4] == "1") Log.Emit(new { mimeType }); };
Job.SetOriginalSizeActual = size => {
    Log.Info("Setting original size: " + JobContext.FormatMagnitude(size.ToString(), false));
    if (args[4] == "1") Log.Emit(new { originalSize = size });
};
Job.SetDisplayNameActual = displayName => {
    Log.Info("Updating display name to : " + (displayName ?? "null"));
    if (args[4] == "1") Log.Emit(new { displayName });
};
var Notification = new FunctionNotification(Log, args[4] == "1");
void SendNotification(string severity, string title, string message = null) {
    int level = severity.ToLowerInvariant() switch {
        "critical" or "error" => 3,
        "warning" => 2,
        _ => 0
    };
    if (args[4] == "1") Log.Emit(new { severity = level, title, message });
}
Directory.SetCurrentDirectory(args[2]);
async Task<int> RunFunction() {
#line 1 "Function.cs"
__FUNCTION_BODY__
#line default
}
var output = await RunFunction();
var serializedVariables = JsonSerializer.SerializeToElement(variableStore, options);
var numericTypes = new Dictionary<string,string>();
void CollectTypes(object value, string path) {
    if (value is TimeSpan) numericTypes[path] = "timespan";
    else if (value is long or float or double)
        numericTypes[path] = value is long ? "long" : value is float ? "float" : "double";
    else if (value is System.Collections.IDictionary dictionary) {
        foreach (System.Collections.DictionaryEntry pair in dictionary)
            if (pair.Key is string key) CollectTypes(pair.Value, ChildPath(path,key));
    } else if (value is System.Collections.IList list && value is not byte[]) {
        for (int i = 0; i < list.Count; i++) CollectTypes(list[i], ChildPath(path,i.ToString()));
    }
}
CollectTypes(variableStore, "");
var variableTypes = numericTypes;
numericTypes = new Dictionary<string,string>();
CollectTypes(Job.OriginalMetadata, "original");
CollectTypes(Job.Metadata, "current");
CollectTypes(Job.Parameters, "parameters");
var metadataFromOriginal = Job.OriginalMetadata != null && ReferenceEquals(Job.OriginalMetadata, Job.Metadata);
File.WriteAllText(args[1], JsonSerializer.Serialize(new { output, Variables = serializedVariables, numericTypes = variableTypes, Job.FailureReason, Job.SelectedWorkingFile, Job.KeepPreviousWorkingFile, Job.WorkingFileReset, Job.WorkingFileSize, Job.LastValidWorkingFileSize, identities = new { StringHelperSilent = Job.StringHelper.Silent, Job.IsRemote, Job.IsDocker, Job.IsWindows, Job.IsLinux, Job.IsArm, Job.IsMac, Job.RunnerUid, Job.Agent, Job.Library, Job.LibraryPath, Job.LibraryOutput, Job.LibraryExtensions, Job.ThumbnailSet, Job.Metadata, Job.OriginalMetadata, Job.Parameters, MetadataTypes = numericTypes, MetadataFromOriginal = metadataFromOriginal } }, options));

class JobVariables(Dictionary<string, object> values) {
    public object Get(string name) => values.GetValueOrDefault(name);
    public void Set(string name, object value) => values[name] = value;
    public bool Has(string name) => values.ContainsKey(name);
    public bool Remove(string name) => values.Remove(name);
    public object this[string name] { get => Get(name); set => Set(name, value); }
    public IEnumerable<string> Keys => values.Keys;
}

class JobLog(string path) : Noctiflux.Scripting.IJobLog {
    private readonly object eventLock = new();
    public void Emit(object entry) {
        lock (eventLock) File.AppendAllText(path, JsonSerializer.Serialize(entry) + Environment.NewLine);
    }
    public StringBuilder History { get; } = new();
    public void Raw(string message) {
        History.AppendLine(message);
        Emit(new { log = message ?? "", history = message ?? "" });
    }
    private void Write(string label, string level, string text) {
        var history = DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss.fff", CultureInfo.InvariantCulture)
                           + " [" + level + "] -> " + text;
        History.AppendLine(history);
        Emit(new { log = label + ": " + text, history });
    }
    public string GetTail(int length = 50) => "";
    public void Table<T>(IEnumerable<T> items, string title = null, string[] propertyNames = null) {
        var text = new StringBuilder().AppendLine();
        var props = propertyNames == null || propertyNames.Length == 0
            ? typeof(T).GetProperties()
            : propertyNames.Select(name => typeof(T).GetProperty(name)).Where(p => p != null).ToArray();
        if (props.Length == 0) {
            Info(text.AppendLine("No properties to display.").ToString());
            return;
        }
        var headers = props.Select(p => p.Name).ToArray();
        var widths = headers.Select(name => name.Length).ToArray();
        var rows = items.Select(item => props.Select(p => p.GetValue(item)?.ToString() ?? "").ToArray()).ToList();
        foreach (var row in rows)
            for (int i = 0; i < row.Length; i++) widths[i] = Math.Max(widths[i], row[i].Length);
        string FormatRow(string[] values) =>
            "| " + string.Join(" | ", values.Select((value, i) => value.PadRight(widths[i]))) + " |";
        if (!string.IsNullOrWhiteSpace(title)) text.AppendLine(title);
        text.AppendLine(FormatRow(headers));
        text.AppendLine("|" + string.Join("|", widths.Select(width => new string('-', width + 2))) + "|");
        foreach (var row in rows) text.AppendLine(FormatRow(row));
        Info(text.AppendLine().ToString());
    }
    public void Section(string header, string content, Noctiflux.Scripting.LogType logType = Noctiflux.Scripting.LogType.Info) {
        if (string.IsNullOrWhiteSpace(content)) return;
        var title = " " + header + " ";
        if (title.Length > 120) title = title[..120];
        int padding = 120 - title.Length;
        var heading = new string('-', padding / 2) + title + new string('-', padding - padding / 2);
        var message = Environment.NewLine + heading + Environment.NewLine + content + Environment.NewLine + new string('-', 120);
        switch (logType) {
            case Noctiflux.Scripting.LogType.Error: Error(message); break;
            case Noctiflux.Scripting.LogType.Warning: Warn(message); break;
            case Noctiflux.Scripting.LogType.Debug: Debug(message); break;
            default: Info(message); break;
        }
    }
    public void Debug(string text) => Write("Debug", "DBUG", text);
    public void Info(string text) => Write("Info", "INFO", text);
    public void Warn(string text) => Write("Warning", "WARN", text);
    public void Error(string text) => Write("Error", "ERRR", text);
}
class FunctionNotification(JobLog logger, bool available) {
    public void Info(string title, string message = null) => Send(0, title, message);
    public void Success(string title, string message = null) => Send(1, title, message);
    public void Warning(string title, string message = null) => Send(2, title, message);
    public void Error(string title, string message = null) => Send(3, title, message);
    private void Send(int severity, string title, string message) {
        if (string.IsNullOrWhiteSpace(title)) logger.Warn("Notification not sent, no title given");
        else if (!available) logger.Warn("Notifications are not available, notification not sent: " + title);
        else logger.Emit(new { severity, title, message = string.IsNullOrWhiteSpace(message) ? "" : message });
    }
}
namespace SharpCompress.Common {
    public class SharpCompressException : Exception {
        public SharpCompressException() { }
        public SharpCompressException(string message) : base(message) { }
        public SharpCompressException(string message, Exception inner) : base(message, inner) { }
    }
    public class ArchiveOperationException : SharpCompressException {
        public ArchiveOperationException() { }
        public ArchiveOperationException(string message) : base(message) { }
        public ArchiveOperationException(string message, Exception inner) : base(message, inner) { }
    }
}
namespace Noctiflux.Scripting.Models {
    class LibraryOutputOptions {
        public bool ReplaceOriginal { get; set; }
        public string OutputDestination { get; set; } = "";
        public bool AlwaysMove { get; set; }
        public FileCompleteAction OnCompletion { get; set; }
    }
    class LibraryExtensionOptions {
        public string[] Extensions { get; set; } = [];
        public string[] Filters { get; set; } = [];
        public bool ExcludeHidden { get; set; }
        public string[] ExclusionFilters { get; set; } = [];
        public FileTypeMode FileTypes { get; set; }
    }
}
namespace Noctiflux.Scripting {
    readonly struct Result<T> {
        public T Value { get; }
        public T ValueOrDefault => Value;
        public string Error { get; }
        public bool IsFailed { get; }
        private Result(bool failed, T value, string error) => (IsFailed, Value, Error) = (failed, value, error);
        public static Result<T> Success(T value) => new(false, value, null);
        public static Result<T> Fail(string error) => new(true, default, error);
        public static implicit operator Result<T>(T value) => Success(value);
        public static implicit operator T(Result<T> value) {
            if (!value.IsFailed) return value.Value;
            if (!string.IsNullOrEmpty(value.Error)) throw new Exception(value.Error);
            throw new InvalidOperationException("Cannot cast an error Result to TValue.");
        }
        public bool Failed(out string error) { error = IsFailed ? Error : ""; return IsFailed; }
        public bool Success(out T value) { value = Value; return !IsFailed; }
        public bool Is(T value) => !IsFailed && object.Equals(value, Value);
        public TResult Match<TResult>(Func<T,TResult> value, Func<string,TResult> error) =>
            IsFailed ? error(Error) : value(Value);
    }

    enum FileCompleteAction { KeepOriginal, DeleteFile, DeleteFolder }
    enum FileTypeMode { Custom, Video, Audio, Image, ComicBook, AudioBook, EBook, Any = 99 }
    enum MetaInfoType { Movie, TV, Music }
    class CastMember {
        public string Actor { get; set; }
        public string Role { get; set; }
        public string Photo { get; set; }
    }
    class MetaInfo {
        public string MetaId { get; set; }
        public string Title { get; set; }
        public string Subtitle { get; set; }
        public string Rating { get; set; }
        public string Overview { get; set; }
        public string OriginalLanguage { get; set; }
        public string Poster { get; set; }
        public string BackgroundImage { get; set; }
        public string LogoImage { get; set; }
        public TimeSpan? Duration { get; set; }
        public int? SeasonNumber { get; set; }
        public int? EpisodeNumber { get; set; }
        public int? LastEpisodeNumber { get; set; }
        public MetaInfoType Type { get; set; }
        public DateTime ReleaseDate { get; set; }
        public string[] Creators { get; set; }
        public string[] Genres { get; set; }
        public string[] Tags { get; set; }
        public CastMember[] Cast { get; set; }
    }

    enum LogType { Error, Warning, Info, Debug, Raw }
    interface IJobLog {
        void Table<T>(IEnumerable<T> items, string title = null, string[] propertyNames = null);
        void Raw(string message);
        void Info(string message);
        void Debug(string message);
        void Warn(string message);
        void Error(string message);
        void Section(string header, string content, LogType logType = LogType.Info);
        string GetTail(int length = 50);
    }
}
namespace Noctiflux.Scripting {
    class ObjectReference {
        public string Name { get; set; }
        public Guid Uid { get; set; }
        public string Type { get; set; }
        public override string ToString() => Name ?? "";
    }
    class RunIdentities {
        public string[] ArchiveLister { get; set; }
        public bool StringHelperSilent { get; set; }
        public bool IsWindows { get; set; } = OperatingSystem.IsWindows();
        public bool IsLinux { get; set; } = OperatingSystem.IsLinux();
        public bool IsRemote { get; set; }
        public bool IsDocker { get; set; }
        public bool IsArm { get; set; } = System.Runtime.InteropServices.RuntimeInformation.ProcessArchitecture
            is System.Runtime.InteropServices.Architecture.Arm or System.Runtime.InteropServices.Architecture.Arm64;
        public bool IsMac { get; set; } = OperatingSystem.IsMacOS();
        public JsonElement? Parameters { get; set; }
        public JsonElement? OriginalMetadata { get; set; }
        public bool MetadataFromOriginal { get; set; }
        public JsonElement? Metadata { get; set; }
        public Dictionary<string,string> MetadataTypes { get; set; } = new();
        public string[] ImageEncoder { get; set; }
        public bool ThumbnailSet { get; set; }
        public List<KeyValuePair<string,string>> AgentMappings { get; set; }
        public Dictionary<string,string> NumericTypes { get; set; } = new();
        public long StartedAtUtcTicks { get; set; }
        public Dictionary<string,string> FileProperties { get; set; } = new();
        public string[] PreviousLog { get; set; } = [];
        public string[] PluginNames { get; set; } = [];
        public Guid RunnerUid { get; set; }
        public ObjectReference Agent { get; set; }
        public ObjectReference Library { get; set; }
        public string LibraryPath { get; set; }
        public LibraryOutputOptions LibraryOutput { get; set; }
        public LibraryExtensionOptions LibraryExtensions { get; set; }
    }
    class JobContext(Dictionary<string, object> variables, JobLog logger, string original,
                         string working, string libraryFile, string relative, string temp, long size, long lastValid,
                         bool originalDirectory, bool workingDirectory) {
        public Tools.IArchiveHelper ArchiveHelper { get; internal set; }
        public Noctiflux.Scripting.Tools.MathHelper MathHelper { get; } = new(logger);
        public Noctiflux.Scripting.Tools.CheckSumHelper CheckSumHelper { get; } = new();
        public bool IsWindows { get; set; }
        public bool IsLinux { get; set; }
        public bool IsArm { get; set; }
        public bool IsMac { get; set; }
        public bool IsRemote { get; set; }
        public bool IsDocker { get; set; }
        public Dictionary<string, object> OriginalMetadata { get; private set; }
        public Dictionary<string, object> Metadata { get; private set; }
        internal void RestoreMetadata(Dictionary<string,object> original, Dictionary<string,object> current) {
            OriginalMetadata = original;
            Metadata = current;
        }
        public void SetMetadata(Dictionary<string,object> metadata) {
            if (OriginalMetadata == null) OriginalMetadata = metadata;
            else Metadata = metadata;
        }
        public Dictionary<string, object> Variables { get; } = variables;
        public Dictionary<string, object> Parameters { get; set; } = new();
        public T GetParameter<T>(string name) {
            if (Parameters.TryGetValue(name, out var value)) return (T)value;
            return typeof(T) == typeof(string) ? (T)(object)string.Empty : default;
        }
        public void SetParameter(string name, object value) => Parameters[name] = value;
        public Func<string, string> PathMapper { get; set; }
        public Func<string, string> PathUnMapper { get; set; }
        public string MapPath(string path) => PathMapper == null ? path : PathMapper(path);
        public string UnMapPath(string path) => PathUnMapper == null ? path : PathUnMapper(path);
        public Func<string, string> GetToolPathActual { get; set; }
        public Action<string, string> StatisticRecorderRunningTotals { get; set; }
        public Action<string, int> StatisticRecorderAverage { get; set; }
        public Action<float> PartPercentageUpdate { get; set; }
        public Action<string, object, int, TimeSpan?> AdditionalInfoRecorder { get; set; }
        public void RecordStatisticRunningTotals(string name, string value) =>
            StatisticRecorderRunningTotals?.Invoke(name, value);
        public void RecordStatisticAverage(string name, int value) => StatisticRecorderAverage?.Invoke(name, value);
        public void RecordAdditionalInfo(string name, object value, int steps, TimeSpan? expiry) =>
            AdditionalInfoRecorder?.Invoke(name, value, steps, expiry);
        public Func<Guid[], bool, int> SetTagsFunction { get; set; }
        public Func<string[], bool, int> SetTagsByNameFunction { get; set; }
        public void SetTagsByUid(IEnumerable<Guid> tags, bool replace) => SetTagsFunction?.Invoke(tags.ToArray(), replace);
        public int AddTags(params string[] names) => SetTagsByNameFunction?.Invoke(names, false) ?? 0;
        public int SetTags(params string[] names) => SetTagsByNameFunction?.Invoke(names, true) ?? 0;
        public Func<string,string> GetPropertyActual { get; set; }
        public Action<string,string> SetPropertyActual { get; set; }
        public string GetProperty(string name) => GetPropertyActual(name);
        public void SetProperty(string name, string value) => SetPropertyActual(name, value);
        public Action<List<string>> SetTraitsActual { get; set; }
        public void SetTraits(params string[] traits) => SetTraitsActual(traits?.ToList() ?? new List<string>());
        public Action<string,string,Noctiflux.Scripting.MetaInfo> SetMetaReferenceActual { get; set; }
        public void SetMetaReference(string metaId, string metaIdAdditional, Noctiflux.Scripting.MetaInfo metadata) =>
            SetMetaReferenceActual?.Invoke(metaId, metaIdAdditional, metadata);
        public Action<string> MimeTypeUpdater { get; set; }
        public void SetMimeType(string mimeType) => MimeTypeUpdater?.Invoke(mimeType);
        public Action<long> SetOriginalSizeActual { get; set; }
        public void SetOriginalSize(long size) => SetOriginalSizeActual?.Invoke(size);
        public Action<string> SetDisplayNameActual { get; set; }
        public void SetDisplayName(string displayName) => SetDisplayNameActual(displayName);
        public Func<string, bool> LogContainsActual { get; set; }
        public bool LogContains(string text) => LogContainsActual?.Invoke(text) ?? false;
        public Func<string, bool> HasPluginActual { get; set; }
        public string GetToolPath(string tool) => GetToolPathActual == null ? "" : GetToolPathActual(tool);
        public bool HasPlugin(string name) => HasPluginActual?.Invoke(name) ?? false;
        public bool MatchesVariable(string variableName, string input) {
            if (string.IsNullOrWhiteSpace(input)) {
                Log.Info("Input not set, does not match anything");
                return false;
            }
            var patterns = GetToolPathActual(variableName);
            if (string.IsNullOrEmpty(patterns)) {
                Log.Warn("Variable not found: " + variableName);
                return false;
            }
            foreach (var pattern in patterns.Split(new[] { "\\r\\n", "\\n", "\\r" }, StringSplitOptions.RemoveEmptyEntries)) {
                if (pattern.Equals(input, StringComparison.InvariantCultureIgnoreCase)) return true;
                var end = pattern.LastIndexOf('/');
                if (!pattern.StartsWith('/') || end < 1) continue;
                var options = pattern[(end + 1)..].Contains('i') ? RegexOptions.IgnoreCase : RegexOptions.None;
                try {
                    if (Regex.IsMatch(input, pattern[1..end], options)) return true;
                } catch (ArgumentException) { continue; }
            }
            return false;
        }
        public Func<string,string> GetPluginSettingsJson { get; set; }
        public T GetPluginSettings<T>() {
            var ns = typeof(T).Namespace;
            if (string.IsNullOrEmpty(ns)) return default;
            var json = GetPluginSettingsJson(ns[(ns.IndexOf('.') + 1)..]);
            if (string.IsNullOrEmpty(json)) return default;
            try {
                return JsonSerializer.Deserialize<T>(json);
            } catch (Exception e) {
                string reason = "Failed deserializing plugin settings: " + e.Message;
                Log.Error(reason + Environment.NewLine + json);
                throw new Exception(reason);
            }
        }
        private static string FormatChannels(string text) {
            text = text.Trim();
            if (!decimal.TryParse(text, NumberStyles.Number, CultureInfo.InvariantCulture, out var value))
                return text.ToLowerInvariant() switch { "mono" => "Mono", "stereo" => "Stereo", "quad" => "Quad", _ => text };
            var rounded = Math.Round(value, 1, MidpointRounding.AwayFromZero);
            return rounded switch {
                1 => "Mono", 2 => "Stereo", 3 => "2.1", 4 => "Quad", 5 => "5.0",
                6 => "5.1", 7 => "7.0", 8 => "7.1", 10 => "9.1", _ => rounded.ToString("0.#", CultureInfo.InvariantCulture)
            };
        }
        private static string FormatDate(object value, string pattern) {
            var text = value?.ToString() ?? "";
            DateTime date;
            if (value is DateTime stamp) date = stamp;
            else if (value is long ticks) date = new DateTime(ticks);
            else if (value is double number) date = new DateTime((long)number);
            else if (!DateTime.TryParse(text, out date)) return text;
            if (date == DateTime.MinValue) return text;
            var format = pattern.ToLowerInvariant() switch {
                "date" => "d", "time" => "t", "datetime" => "G", _ => pattern
            };
            return date.ToString(format);
        }
        private static string FormatTitle(string text) {
            string Word(string word) {
                if (word.Contains('-')) return string.Join("-", word.Split('-', StringSplitOptions.RemoveEmptyEntries).Select(Word));
                if (Regex.IsMatch(word, @"^(?:[a-zA-Z][.])+$")) return word.ToUpperInvariant();
                word = word.ToLowerInvariant();
                string Cap(string s) => s.Length == 0 ? s : char.ToUpperInvariant(s[0]) + s[1..];
                foreach (var prefix in new[]{"o'", "mc", "mac"})
                    if (word.StartsWith(prefix) && word.Length > prefix.Length) return Cap(prefix) + Cap(word[prefix.Length..]);
                return Cap(word);
            }
            var title = string.Join(" ", text.Split(' ', StringSplitOptions.RemoveEmptyEntries).Select(Word));
            title = Regex.Replace(title, @"\\b[ivxlcdm]+\\b", m => m.Value.ToUpperInvariant(), RegexOptions.IgnoreCase);
            var key = Regex.Replace(title.ToLowerInvariant().Replace("the ", ""), @"[,./\\\\‐ -]", "");
            return key == "acdc" ? "AC/DC" : title;
        }
        internal static string FormatMagnitude(string text, bool bitrate) {
            if (!long.TryParse(text, out long number)) return text;
            string[] units = bitrate ? ["bps", "kbps", "Mbps", "Gbps", "Tbps"] : ["B", "KB", "MB", "GB", "TB"];
            decimal scaled = number;
            int index = 0;
            while (scaled >= 1000 && index < units.Length - 1) {
                scaled /= 1000;
                index++;
            }
            return scaled.ToString(bitrate ? "0.#" : "0.##", CultureInfo.CurrentCulture) + " " + units[index];
        }
        private static object NestedMember(object value, string name) {
            if (value == null) return null;
            if (value is JsonElement json)
                return json.ValueKind == JsonValueKind.Object && json.TryGetProperty(name, out var child) ? child : null;
            if (value is IDictionary<string,object> members) return members.TryGetValue(name, out var member) ? member : null;
            var type = value.GetType();
            var property = type.GetProperty(name);
            if (property != null) return property.GetValue(value);
            return type.GetField(name)?.GetValue(value);
        }
        internal DateTime StartedAtUtc { get; set; }
        public string ReplaceVariables(string input, bool stripMissing = false) {
            if (string.IsNullOrEmpty(input)) return "";
            const string name = "[a-zA-Z_][a-zA-Z0-9_.]*";
            foreach (Match match in Regex.Matches(input, "{(" + name + ")(?:[|]([^{}]*))?}")) {
                var key = match.Groups[1].Value;
                object value;
                var suffix = new Stack<string>();
                while (!Variables.TryGetValue(key, out value)) {
                    int dot = key.LastIndexOf('.');
                    if (dot < 0) break;
                    suffix.Push(key[(dot+1)..]);
                    key = key[..dot];
                }
                foreach (var part in suffix)
                    value = NestedMember(value, part);
                value = match.Groups[1].Value switch {
                    "time.now" => DateTime.Now.ToShortTimeString(),
                    "time.processing" => (DateTime.UtcNow - StartedAtUtc).ToString(),
                    "time.processing_seconds" => DateTime.UtcNow - StartedAtUtc,
                    _ => value
                };
                if (value == null && !stripMissing) continue;
                var text = value?.ToString() ?? "";
                foreach (var format in match.Groups[2].Value.Split('|')) {
                    text = format.ToLowerInvariant() switch {
                        "lower" or "lowercase" or "lcase" => text.ToLowerInvariant(),
                        "upper" or "!" => text.ToUpperInvariant(),
                        "size" or "filesize" => FormatMagnitude(text, false),
                        "bitrate" => FormatMagnitude(text, true),
                        "channels" or "channel_layout" or "channellayout" => FormatChannels(text),
                        "name" or "title" => FormatTitle(text),
                        "file" or "filename" or "safe" => string.Concat(text.Replace(" : ", " - ").Replace(": ", " - ")
                            .Where(c => c >= 32 && !(@"<>:/|?*".Contains(c) || c == (char)34 || c == (char)92))).TrimEnd('.', ' '),
                        "date" or "time" or "datetime" => FormatDate(value, format),
                        _ when Regex.IsMatch(format, @"^[dMyhHmsft\\s:./_-]{2,}$") => FormatDate(value, format),
                        "dots" => text.Replace(' ', '.'),
                        "nospaces" => text.Replace(" ", ""),
                        "count" => text.Length.ToString(),
                        "the" when text.StartsWith("The ", StringComparison.OrdinalIgnoreCase) => text[4..].Trim() + ", The",
                        "urlencode" => System.Web.HttpUtility.UrlEncode(text),
                        "htmlencode" => System.Net.WebUtility.HtmlEncode(text),
                        _ => text
                    };
                    value = text;
                }
                var token = match.Value;
                if (string.IsNullOrWhiteSpace(text)) {
                    input = input.Replace("(" + token + ")", token).Replace("[" + token + "]", token);
                    input = Regex.Replace(input, @"\\s*" + Regex.Escape(token) + @"\\s*", " ");
                } else input = input.Replace(token, text.Trim());
            }
            foreach (var pair in Variables) {
                var prefix = "{" + Regex.Escape(pair.Key);
                var replacement = pair.Value?.ToString() ?? "";
                if (Regex.IsMatch(input, prefix + "}"))
                    input = Regex.Replace(input, prefix + "}", replacement, RegexOptions.IgnoreCase);
                if (Regex.IsMatch(input, prefix + "!}"))
                    input = Regex.Replace(input, prefix + "!}", replacement.ToUpper(), RegexOptions.IgnoreCase);
            }
            if (stripMissing) input = Regex.Replace(input, "{" + name + "}", "");
            return input.Trim();
        }
        public int GetCpuThreads() {
            int threads = Environment.ProcessorCount;
            if (threads == 1) threads = 6;
            if (TryGetVariable<int>("CpuThreads", out var configured)) threads = configured;
            return int.TryParse(Environment.GetEnvironmentVariable("CPU_THREADS"), out var overrideValue)
                ? overrideValue : threads;
        }
        internal bool ThumbnailSet { get; set; }
        internal string[] ImageEncoder { get; set; }
        public Action<byte[]> SetThumbnailActual { get; set; }
        private MemoryStream DownloadThumbnail(string target) {
            const int limit = 10 * 1024 * 1024;
            Log.Info("URL specified for thumbnail image: " + target);
            using var client = new HttpClient();
            using var response = client.GetAsync(target, HttpCompletionOption.ResponseHeadersRead).GetAwaiter().GetResult();
            if (!response.IsSuccessStatusCode) throw new IOException("Failed to download: " + response.StatusCode);
            if (response.Content.Headers.ContentLength > limit) throw new IOException("File exceeds maximum allowed size.");
            using var input = response.Content.ReadAsStream();
            var data = new MemoryStream();
            var buffer = new byte[81920];
            int count;
            while ((count = input.Read(buffer)) > 0) {
                if (data.Length + count > limit) throw new IOException("File size exceeded limit during download.");
                data.Write(buffer, 0, count);
            }
            data.Position = 0;
            return data;
        }
        public void SetThumbnail(string file) {
            if (string.IsNullOrWhiteSpace(file)) {
                Log.Warn("No file specified for thumbnail image");
                return;
            }
            var target = ReplaceVariables(file, true);
            try {
                bool remote = target.StartsWith("http:", StringComparison.OrdinalIgnoreCase) ||
                              target.StartsWith("https:", StringComparison.OrdinalIgnoreCase);
                Stream stream;
                if (remote) {
                    try { stream = DownloadThumbnail(target); }
                    catch (Exception e) { Log.Warn(e.Message); return; }
                } else stream = File.OpenRead(target);
                using Stream source = stream;
                SetThumbnailActual(EncodeImage(source, "thumbnail"));
                ThumbnailSet = true;
            } catch (Exception e) {
                Log.Info("Failed creating thumbnail: " + e.Message);
            }
        }
        private byte[] EncodeImage(Stream source, string operation) {
            var start = new ProcessStartInfo(ImageEncoder[0]) {
                UseShellExecute = false, RedirectStandardInput = true,
                RedirectStandardOutput = true, RedirectStandardError = true
            };
            start.ArgumentList.Add(ImageEncoder[1]);
            start.ArgumentList.Add(operation);
            using var process = Process.Start(start);
            using var output = new MemoryStream();
            var read = process.StandardOutput.BaseStream.CopyToAsync(output);
            var error = process.StandardError.ReadToEndAsync();
            try { source.CopyTo(process.StandardInput.BaseStream); }
            finally { process.StandardInput.Close(); }
            process.WaitForExit();
            read.GetAwaiter().GetResult();
            if (process.ExitCode != 0) throw new IOException(error.GetAwaiter().GetResult().Trim());
            return output.ToArray();
        }
        public Action<string> LogImageActual { get; set; }
        public void LogImage(string path) => LogImageActual?.Invoke(path);
        internal void WriteLogImage(string path) {
            if (string.IsNullOrWhiteSpace(path) || !File.Exists(path)) return;
            try {
                using var stream = File.OpenRead(path);
                var image = Convert.ToBase64String(EncodeImage(stream, "log-image"));
                Log.Emit(new { imageLog = "data:image/jpeg;base64," + image + ":640x480" });
            } catch (Exception e) {
                Log.Warn("Failed logging image '" + path + "': " + e.Message);
            }
        }
        public bool HasThumbnailBeenSet() => ThumbnailSet;
        public string NewGuid() => Guid.NewGuid().ToString();
        public string GetSafeFilename(string input) {
            if (string.IsNullOrEmpty(input)) return string.Empty;
            var invalid = Path.GetInvalidFileNameChars();
            var cleaned = input.Replace(":", " - ").Where(c => c != (char)34 && !invalid.Contains(c));
            return Regex.Replace(string.Concat(cleaned), @"\\s{2,}", " ").Trim();
        }
        public string GetSafeName(string fullFileName) {
            var name = Tools.FileHelper.GetShortFileName(fullFileName);
            var directory = Tools.FileHelper.GetDirectory(fullFileName);
            var invalid = Path.GetInvalidFileNameChars();
            if (invalid.Contains(':')) {
                name = name.Replace(" : ", " - ").Replace(": ", " - ");
                directory = directory.Replace(" : ", " - ").Replace(": ", " - ");
            }
            foreach (var c in invalid) {
                var replacement = c == ':' ? " - " : "";
                name = name.Replace(c.ToString(), replacement);
                if (c != Path.DirectorySeparatorChar && c != Path.PathSeparator)
                    directory = directory.Replace(c.ToString(), replacement);
            }
            directory = Regex.Replace(directory, "^([a-z]) - ", "$1:", RegexOptions.IgnoreCase);
            char separator = directory.Contains((char)92) ? (char)92 : '/';
            if (directory.EndsWith(separator)) directory = directory[..^1];
            return directory + separator + name;
        }
        public JobLog Log { get; } = logger;
        public Tools.StringHelper StringHelper { get; } = new(logger);
        public string FileName { get; } = original;
        public string WorkingFile { get; private set; } = working;
        public string SelectedWorkingFile { get; private set; }
        public bool KeepPreviousWorkingFile { get; private set; }
        public bool WorkingFileReset { get; private set; }
        public string WorkingFileName => string.IsNullOrWhiteSpace(WorkingFile) ? "" : Path.GetFileName(Path.TrimEndingDirectorySeparator(WorkingFile));
        public ObjectReference Agent { get; set; }
        public ObjectReference Library { get; set; }
        public string LibraryPath { get; set; }
        public LibraryOutputOptions LibraryOutput { get; set; }
        public LibraryExtensionOptions LibraryExtensions { get; set; }
        public string LibraryFileName { get; } = libraryFile;
        public string RelativeFile { get; } = relative;
        public string TempPath { get; } = temp;
        public Guid RunnerUid { get; set; }
        public string TempPathHost {
            get {
                var root = Environment.GetEnvironmentVariable("TempPathHost");
                return string.IsNullOrEmpty(root) ? TempPath : Path.Combine(root, "Runner-" + RunnerUid);
            }
        }
        public string TempPathName => new DirectoryInfo(TempPath).Name;
        public long WorkingFileSize { get; private set; } = size;
        public long LastValidWorkingFileSize { get; private set; } = lastValid;
        public bool IsDirectory { get; private set; } = workingDirectory;
        public bool OriginalIsDirectory { get; } = originalDirectory;
        public void SetWorkingFile(string filename, bool dontDeletePrevious = false) {
            if (string.IsNullOrWhiteSpace(filename)) throw new ArgumentException("No file set");
            bool reference = Regex.IsMatch(filename, @"^\\w{2,}:");
            string mapped = null;
            if (!reference && OperatingSystem.IsWindows() && filename.StartsWith('/') && !filename.StartsWith("//")) {
                var local = MapPath(filename);
                if (Path.IsPathFullyQualified(local)) mapped = local;
            }
            string selected = reference ? filename : Path.GetFullPath(mapped ?? filename, TempPath);
            ApplyWorkingFile(selected, reference, false, mapped == null ? null : filename);
            KeepPreviousWorkingFile = dontDeletePrevious;
        }
        public void ResetWorkingFile() {
            if (WorkingFile == FileName) return;
            ApplyWorkingFile(FileName, false, true);
            KeepPreviousWorkingFile = false;
        }
        private void ApplyWorkingFile(string path, bool reference, bool reset, string authored = null) {
            if (!reset || !OriginalIsDirectory)
                WorkingFileSize = reference ? 0 : new FileInfo(path).Length;
            if (WorkingFileSize > 1) LastValidWorkingFileSize = WorkingFileSize;
            WorkingFile = authored ?? path;
            SelectedWorkingFile = reset ? null : path;
            WorkingFileReset = reset;
            if (reference) return;
            if (IsDirectory) {
                Variables["folder.path"] = path;
                Variables["folder.name"] = WorkingFileName;
                Variables["folder.size"] = GetDirectorySize(reset ? path : Path.GetDirectoryName(path));
            } else {
                Variables["file.path"] = path;
                Variables["file.name"] = WorkingFileName;
                Variables["file.stem"] = Path.GetFileNameWithoutExtension(path);
                Variables["file.extension"] = Variables["ext"] = Path.GetExtension(path);
                Variables["file.size"] = WorkingFileSize;
                var parent = Path.GetDirectoryName(path);
                Variables["folder.path"] = parent ?? "";
                Variables["folder.name"] = Path.GetFileName(parent) ?? "";
                Variables["folder.size"] = GetDirectorySize(parent);
            }
        }
        public bool FileExists(string filename) => File.Exists(filename);
        public string CopyToTemp(string filename = null) {
            filename ??= WorkingFile;
            var source = new FileInfo(filename);
            if (source.Directory?.FullName == TempPath) return filename;
            var destination = Path.Combine(TempPath, source.Name);
            File.Copy(filename, destination, overwrite: true);
            return destination;
        }
        public long GetDirectorySize(string directory) => new Tools.FileHelper().GetDirectorySize(directory);
        public string FailureReason { get; set; }
        public object GetVariable(string name) => string.IsNullOrWhiteSpace(name) ? null :
            Variables.FirstOrDefault(entry => string.Equals(entry.Key, name, StringComparison.OrdinalIgnoreCase)).Value;
        public T GetVariable<T>(string name, T defaultValue = default) =>
            TryGetVariable<T>(name, out var value) ? value : defaultValue;
        public T RemoveVariable<T>(string name, T defaultValue = default) =>
            TryRemoveVariable<T>(name, out var value) ? value : defaultValue;
        public bool TryGetVariable<T>(string name, out T value) => Read(name, false, out value);
        public bool TryRemoveVariable<T>(string name, out T value) => Read(name, true, out value);
        private bool Read<T>(string name, bool remove, out T value) {
            value = default;
            if (string.IsNullOrWhiteSpace(name)) return false;
            var key = Variables.Keys.FirstOrDefault(k => string.Equals(k, name, StringComparison.OrdinalIgnoreCase));
            if (key == null) return false;
            var raw = Variables[key];
            if (remove) Variables.Remove(key);
            if (raw == null) return false;
            if (raw is T exact) { value = exact; return true; }
            var type = Nullable.GetUnderlyingType(typeof(T)) ?? typeof(T);
            var text = raw.ToString().Trim();
            var culture = CultureInfo.InvariantCulture;
            object converted;
            try {
                if (type == typeof(string)) converted = raw.ToString();
                else if (type == typeof(bool)) {
                    converted = text.ToLowerInvariant() switch {
                        "true" or "1" or "yes" or "on" => true,
                        "false" or "0" or "no" or "off" => false,
                        _ when raw is byte or sbyte or short or ushort or int or uint or long or ulong
                            or float or double or decimal => Convert.ToDouble(raw, culture) != 0,
                        _ => throw new FormatException()
                    };
                } else if (type.IsEnum) {
                    converted = Enum.Parse(type, text, true);
                    if (!type.IsDefined(typeof(FlagsAttribute), false) && !Enum.IsDefined(type, converted))
                        throw new FormatException();
                } else if (type == typeof(int)) converted = (int)double.Parse(text, NumberStyles.Any, culture);
                else if (type == typeof(long)) converted = (long)double.Parse(text, NumberStyles.Any, culture);
                else if (type == typeof(float)) converted = float.Parse(text, NumberStyles.Any, culture);
                else if (type == typeof(double)) converted = double.Parse(text, NumberStyles.Any, culture);
                else if (type == typeof(List<string>) || type == typeof(string[])) {
                    var items = raw is System.Collections.IEnumerable sequence
                        ? sequence.Cast<object>().Select(x => x?.ToString() ?? "").ToList()
                        : new List<string> {raw.ToString()};
                    converted = type == typeof(string[]) ? items.ToArray() : items;
                } else {
                    try {
                        converted = Convert.ChangeType(raw, type, culture);
                    } catch (Exception e) when (e is FormatException or InvalidCastException or OverflowException) {
                        if (type.IsPrimitive || type == typeof(decimal)) throw;
                        var json = raw is string source ? source : JsonSerializer.Serialize(raw);
                        if (string.IsNullOrWhiteSpace(json)) return false;
                        converted = JsonSerializer.Deserialize(json, typeof(T));
                        if (converted == null) return false;
                    }
                }
                value = (T)converted;
                return true;
            } catch (JsonException e) {
                Log.Info($"Failed to convert variable '{name}' of type {raw.GetType().Name} to {typeof(T).Name}: {e.Message}");
                return false;
            } catch (Exception e) when (e is FormatException or OverflowException or InvalidCastException or ArgumentException) {
                Log.Info($"Failed to convert variable '{name}' with value '{raw}' to {(type == typeof(bool) ? "bool" : type.Name)}.");
                return false;
            }
        }
        public int Fail(string reason) {
            FailureReason = reason;
            Log.Error(reason);
            return -1;
        }
    }
}
namespace Noctiflux.Scripting.Tools {
    interface IArchiveHelper {
        Noctiflux.Scripting.Result<bool> Extract(string archivePath, string destinationPath, Action<float> percentCallback = null);
        Noctiflux.Scripting.Result<bool> Compress(string path, string output, string pattern = "", bool allDirectories = false, Action<float> percentCallback = null);
        Noctiflux.Scripting.Result<bool> FileExists(string archivePath, string file);
        Noctiflux.Scripting.Result<bool> AddToArchive(string archivePath, string file);
        Noctiflux.Scripting.Result<int> GetFileCount(string archivePath, string pattern);
    }
    class ArchiveHelper(Noctiflux.Scripting.IJobLog logger, string[] archiveLister) : IArchiveHelper {
        public Noctiflux.Scripting.Result<bool> Extract(string archivePath, string destinationPath, Action<float> percentCallback = null) {
            if (!File.Exists(archivePath)) return Noctiflux.Scripting.Result<bool>.Fail("Archive file not found: " + archivePath);
            try {
                if (Regex.IsMatch(archivePath, @"[.](iso|cue|img|dmg)$", RegexOptions.IgnoreCase | RegexOptions.CultureInvariant)) {
                    logger?.Info("Extracting disk image using 7-zip");
                    return ExtractUsingSevenZip(archivePath, destinationPath);
                }
                bool legacySet = archivePath.EndsWith(".rar", StringComparison.OrdinalIgnoreCase) &&
                    File.Exists(Path.ChangeExtension(archivePath, ".r00"));
                if (!legacySet) logger?.Info("About to open archive: " + archivePath);
                using var stream = File.OpenRead(archivePath);
                int total, extracted = 0;
                void CompletedEntry() { extracted++; if (!legacySet) percentCallback?.Invoke(extracted / (float)total * 100); }
                string PrepareTarget(string name) {
                    string relative = name.Replace((char)92, '/');
                    string[] parts = relative.Split('/', StringSplitOptions.RemoveEmptyEntries);
                    if (Path.IsPathRooted(relative) || parts.Length == 0 || parts.Any(p => p == ".."))
                        throw new IOException("Archive entry is outside the destination directory");
                    string target = destinationPath;
                    foreach (string part in parts) {
                        target = Path.Combine(target, part);
                        if (new FileInfo(target).LinkTarget != null)
                            throw new IOException("Archive destination contains a symbolic link");
                    }
                    logger?.Info("Extracting file: " + target);
                    Directory.CreateDirectory(Path.GetDirectoryName(Path.GetFullPath(target)));
                    return target;
                }
                bool rar = IsRarStream(stream);
                if (rar || IsSevenZip(stream)) {
                    var staging = Directory.CreateTempSubdirectory("noctiflux-archive-");
                    try {
                        var files = ArchiveLines("stage-files", archivePath, staging.FullName)
                            .Select(line => JsonSerializer.Deserialize<string[]>(line)).ToList();
                        if (rar && files.Count == 0) {
                            var names = ArchiveLines("list-files", archivePath)
                                .Select(line => JsonSerializer.Deserialize<string>(line)).ToList();
                            if (names.Count > 0) {
                                if (!legacySet) logger?.Info("Total Files: " + names.Count);
                                var partial = Path.Combine(staging.FullName, "continuation");
                                ArchiveLines("stage-continuation", archivePath, partial).ToList();
                                if (File.Exists(partial))
                                    File.Copy(partial, PrepareTarget(names[0]), overwrite:true);
                                else logger?.Info("Extracting file: " + Path.Combine(destinationPath, names[0]));
                                return ExtractUsingUnrar(archivePath, destinationPath);
                            }
                        }
                        total = files.Count;
                        if (!legacySet) logger?.Info("Total Files: " + total);
                        foreach (var file in files) {
                            if (rar && !Directory.Exists(destinationPath)) {
                                logger?.Info("Extracting file: " + Path.Combine(destinationPath, file[0]));
                                return ExtractUsingUnrar(archivePath, destinationPath);
                            }
                            string target = PrepareTarget(file[0]);
                            if (file[1] == null) {
                                if (!rar) throw new InvalidDataException("Incomplete archive member: " + file[0]);
                                File.Create(target).Dispose();
                                return ExtractUsingUnrar(archivePath, destinationPath);
                            }
                            File.Copy(Path.Combine(staging.FullName, file[1]), target, overwrite:true);
                            CompletedEntry();
                        }
                    } finally { staging.Delete(recursive:true); }
                } else if (IsGzip(stream)) {
                    string member = ReadGzipName(stream);
                    total = 1;
                    logger?.Info("Total Files: 1");
                    if (string.IsNullOrEmpty(member)) return ExtractUsingUnrar(archivePath, destinationPath);
                    string target = PrepareTarget(member);
                    stream.Position = 0;
                    using (var gzip = new GZipStream(stream, CompressionMode.Decompress, leaveOpen:true))
                    using (var output = File.Create(target)) gzip.CopyTo(output);
                    CompletedEntry();
                } else if (IsTar(stream)) {
                    total = CountTar(stream, null);
                    stream.Position = 0;
                    logger?.Info("Total Files: " + total);
                    using var reader = new System.Formats.Tar.TarReader(stream);
                    while (reader.GetNextEntry() is { } entry) {
                        if (entry.EntryType == System.Formats.Tar.TarEntryType.Directory) continue;
                        if (entry.EntryType != System.Formats.Tar.TarEntryType.RegularFile &&
                            entry.EntryType != System.Formats.Tar.TarEntryType.V7RegularFile)
                            throw new IOException("Unsupported TAR entry type: " + entry.EntryType);
                        entry.ExtractToFile(PrepareTarget(entry.Name), overwrite:true);
                        CompletedEntry();
                    }
                } else {
                    using var archive = new ZipArchive(stream, ZipArchiveMode.Read);
                    var files = archive.Entries.Where(entry => entry.Name.Length > 0).ToArray();
                    total = files.Length;
                    logger?.Info("Total Files: " + total);
                    foreach (var entry in files) {
                        entry.ExtractToFile(PrepareTarget(entry.FullName), overwrite:true);
                        CompletedEntry();
                    }
                }
                if (!legacySet) logger?.Info($"Extracted: {extracted} File{extracted}");
                return true;
            } catch (Exception e) { return Noctiflux.Scripting.Result<bool>.Fail("Failed to extract archive: " + e.Message); }
        }
        public Noctiflux.Scripting.Result<bool> Compress(string path, string output, string pattern = "",
                                                      bool allDirectories = false, Action<float> percentCallback = null) {
            if (Regex.IsMatch(output, @"[.](rar|cbr)$", RegexOptions.IgnoreCase))
                return WriteUsingRar(output, string.IsNullOrWhiteSpace(pattern) ? path : path + (char)92 + pattern, adding:false);
            var folder = new DirectoryInfo(path);
            if (folder.Exists) {
                bool glob = pattern?.StartsWith("*") == true;
                var files = folder.GetFiles(glob ? pattern : "*", allDirectories ? SearchOption.AllDirectories : SearchOption.TopDirectoryOnly);
                if (!glob && !string.IsNullOrWhiteSpace(pattern)) {
                    var regex = new Regex(pattern, RegexOptions.IgnoreCase | RegexOptions.CultureInvariant);
                    files = files.Where(f => regex.IsMatch(f.Name)).ToArray();
                }
                using var stream = File.Create(output);
                using var archive = new ZipArchive(stream, ZipArchiveMode.Create);
                percentCallback?.Invoke(0);
                foreach (var file in files) {
                    try {
                        archive.CreateEntryFromFile(file.FullName, Path.GetRelativePath(folder.FullName, file.FullName), CompressionLevel.SmallestSize);
                    } catch (Exception e) { logger?.Warn($"Failed to add file to zip: {file.FullName} => {e.Message}"); }
                    percentCallback?.Invoke(0);
                }
                percentCallback?.Invoke(100);
                return true;
            }
            if (!File.Exists(path)) return Noctiflux.Scripting.Result<bool>.Fail("Path does not exist");
            percentCallback?.Invoke(0);
            try {
                using var stream = File.Create(output);
                using var archive = new ZipArchive(stream, ZipArchiveMode.Create);
                archive.CreateEntryFromFile(path, FileHelper.GetShortFileName(path), CompressionLevel.SmallestSize);
            } catch (Exception e) { return Noctiflux.Scripting.Result<bool>.Fail(e.Message); }
            percentCallback?.Invoke(100);
            return true;
        }
        public Noctiflux.Scripting.Result<bool> FileExists(string archivePath, string file) {
            if (!File.Exists(archivePath)) return Noctiflux.Scripting.Result<bool>.Fail("Archive file not found: " + archivePath);
            try {
                using var zip = ZipFile.OpenRead(archivePath);
                return zip.Entries.Any(e => e.FullName.ToLowerInvariant().Equals(file.ToLowerInvariant()));
            } catch (Exception e) { return Noctiflux.Scripting.Result<bool>.Fail(e.Message); }
        }
        public Noctiflux.Scripting.Result<bool> AddToArchive(string archivePath, string file) {
            if (!File.Exists(archivePath)) return Noctiflux.Scripting.Result<bool>.Fail("Archive file not found: " + archivePath);
            if (archivePath.EndsWith(".rar", StringComparison.OrdinalIgnoreCase) || archivePath.EndsWith(".cbr", StringComparison.OrdinalIgnoreCase))
                return WriteUsingRar(archivePath, file, adding:true);
            try {
                using var zip = ZipFile.Open(archivePath, ZipArchiveMode.Update);
                zip.CreateEntryFromFile(file, Path.GetFileName(file));
                return true;
            } catch (Exception e) { return Noctiflux.Scripting.Result<bool>.Fail(e.Message); }
        }
        const string UnknownArchive = "Cannot determine compressed stream type. Supported Archive Formats: Zip, Rar, Tar, GZip, 7Zip";
        static Noctiflux.Scripting.Result<bool> WriteUsingRar(string output, string input, bool adding) {
            try {
                var start = new ProcessStartInfo(Environment.GetEnvironmentVariable("NOCTIFLUX_RAR") ?? "rar") {
                    RedirectStandardOutput=true, RedirectStandardError=true, UseShellExecute=false, CreateNoWindow=true
                };
                start.ArgumentList.Add("a");
                start.ArgumentList.Add(output);
                start.ArgumentList.Add(input);
                using var process = Process.Start(start);
                if (process == null) return Noctiflux.Scripting.Result<bool>.Fail("Failed to start rar process.");
                var drain = process.StandardOutput.BaseStream.CopyToAsync(Stream.Null);
                var error = process.StandardError.ReadToEndAsync();
                Task.WaitAll(drain, error);
                process.WaitForExit();
                if (process.ExitCode == 0) return true;
                return Noctiflux.Scripting.Result<bool>.Fail((adding ? "Failed to add file to RAR archive: " : "Failed to create RAR archive: ") + error.Result);
            } catch (Exception e) { return Noctiflux.Scripting.Result<bool>.Fail((adding ? "Failed to add file to rar archive: " : "Failed to create RAR archive: ") + e.Message); }
        }
        static Noctiflux.Scripting.Result<bool> ExtractUsingSevenZip(string archivePath, string destinationPath) {
            try {
                var start = new ProcessStartInfo(Environment.GetEnvironmentVariable("NOCTIFLUX_7ZIP") ?? "") {
                    RedirectStandardOutput=true, RedirectStandardError=true, UseShellExecute=false, CreateNoWindow=true,
                    ArgumentList={"x", archivePath, "-o" + destinationPath, "-y"}
                };
                using var process = Process.Start(start);
                if (process == null) return Noctiflux.Scripting.Result<bool>.Fail("Failed to start 7z process.");
                Task.WaitAll(process.StandardOutput.BaseStream.CopyToAsync(Stream.Null),
                             process.StandardError.BaseStream.CopyToAsync(Stream.Null));
                process.WaitForExit();
                return process.ExitCode == 0;
            } catch (Exception e) { return Noctiflux.Scripting.Result<bool>.Fail("Failed to extract 7zip archive: " + e.Message); }
        }
        Noctiflux.Scripting.Result<bool> ExtractUsingUnrar(string archivePath, string destinationPath) {
            logger?.Info("Extracting using unrar: " + archivePath);
            try {
                var start = new ProcessStartInfo(Environment.GetEnvironmentVariable("NOCTIFLUX_UNRAR") ?? "") {
                    RedirectStandardOutput=true, RedirectStandardError=true, UseShellExecute=false, CreateNoWindow=true
                };
                start.ArgumentList.Add("x");
                start.ArgumentList.Add(archivePath);
                start.ArgumentList.Add(destinationPath);
                using var process = Process.Start(start);
                if (process == null) return Noctiflux.Scripting.Result<bool>.Fail("Failed to start unrar process.");
                var output = process.StandardOutput.ReadToEndAsync();
                var error = process.StandardError.ReadToEndAsync();
                Task.WaitAll(output, error);
                process.WaitForExit();
                if (process.ExitCode == 0) return true;
                return Noctiflux.Scripting.Result<bool>.Fail("Failed to extract RAR archive: " +
                    (string.IsNullOrWhiteSpace(error.Result) ? output.Result : error.Result));
            } catch (Exception e) { return Noctiflux.Scripting.Result<bool>.Fail("Failed to extract RAR archive: " + e.Message); }
        }
        static bool IsGzip(Stream stream) {
            var matches = stream.ReadByte() == 0x1f && stream.ReadByte() == 0x8b;
            stream.Position = 0;
            return matches;
        }
        static string ReadGzipName(Stream stream) {
            using (var gzip = new GZipStream(stream, CompressionMode.Decompress, leaveOpen:true)) {
                Span<byte> prefix = stackalloc byte[262];
                int read = gzip.ReadAtLeast(prefix, prefix.Length, throwOnEndOfStream:false);
                if (read == prefix.Length && prefix[257..].SequenceEqual("ustar"u8))
                    throw new SharpCompress.Common.ArchiveOperationException(UnknownArchive);
            }
            stream.Position = 3;
            int flags = stream.ReadByte();
            stream.Position = 10;
            if ((flags & 4) != 0) {
                using var header = new BinaryReader(stream, Encoding.Latin1, leaveOpen:true);
                int extra = header.ReadUInt16();
                stream.Seek(extra, SeekOrigin.Current);
            }
            if ((flags & 8) == 0) return null;
            var name = new StringBuilder();
            int next;
            while ((next = stream.ReadByte()) > 0) name.Append((char)next);
            if (next < 0) throw new EndOfStreamException();
            return name.ToString();
        }
        static bool IsRarStream(Stream stream) {
            if (stream.Length < 7) return false;
            Span<byte> signature = stackalloc byte[7];
            stream.ReadExactly(signature);
            stream.Position = 0;
            return signature[..6].SequenceEqual(new byte[]{0x52,0x61,0x72,0x21,0x1a,0x07}) && signature[6] <= 1;
        }
        static bool IsSevenZip(Stream stream) {
            if (stream.Length < 6) return false;
            Span<byte> signature = stackalloc byte[6];
            stream.ReadExactly(signature);
            stream.Position = 0;
            return signature.SequenceEqual(new byte[]{0x37,0x7a,0xbc,0xaf,0x27,0x1c});
        }
        IEnumerable<string> ArchiveLines(params string[] arguments) {
            var start = new ProcessStartInfo(archiveLister[0]) { RedirectStandardOutput=true, RedirectStandardError=true, UseShellExecute=false };
            start.ArgumentList.Add(archiveLister[1]);
            foreach (var argument in arguments) start.ArgumentList.Add(argument);
            using var process = Process.Start(start);
            var error = process.StandardError.ReadToEndAsync();
            while (process.StandardOutput.ReadLine() is string line) yield return line;
            process.WaitForExit();
            if (process.ExitCode != 0) throw new InvalidDataException(error.GetAwaiter().GetResult());
        }
        static bool IsTar(Stream stream) {
            if (stream.Length < 512) return false;
            stream.Position = 257;
            Span<byte> magic = stackalloc byte[5];
            stream.ReadExactly(magic);
            stream.Position = 0;
            return magic.SequenceEqual("ustar"u8);
        }
        static int CountTar(Stream stream, Regex regex) {
            using var reader = new System.Formats.Tar.TarReader(stream, leaveOpen:true);
            int count = 0;
            while (reader.GetNextEntry() is { } entry)
                if (entry.EntryType != System.Formats.Tar.TarEntryType.Directory && (regex == null || regex.IsMatch(entry.Name)))
                    count++;
            return count;
        }
        public Noctiflux.Scripting.Result<int> GetFileCount(string archivePath, string pattern) {
            if (!File.Exists(archivePath)) return Noctiflux.Scripting.Result<int>.Fail("Archive file not found: " + archivePath);
            var regex = new Regex(pattern, RegexOptions.IgnoreCase);
            using var stream = File.OpenRead(archivePath);
            int first = stream.ReadByte(), second = stream.ReadByte();
            stream.Position = 0;
            if (IsSevenZip(stream) || IsRarStream(stream))
                return ArchiveLines("list-files", archivePath).Count(line => regex.IsMatch(JsonSerializer.Deserialize<string>(line)));
            if (first == 0x1f && second == 0x8b) {
                var name = ReadGzipName(stream);
                return !string.IsNullOrEmpty(name) && regex.IsMatch(name) ? 1 : 0;
            }
            if (IsTar(stream)) return CountTar(stream, regex);
            try {
                using var zip = new ZipArchive(stream, ZipArchiveMode.Read);
                return zip.Entries.Count(e => e.Name.Length > 0 && regex.IsMatch(e.FullName));
            } catch (InvalidDataException) when (first != 'P' || second != 'K') {
                throw new SharpCompress.Common.ArchiveOperationException(UnknownArchive);
            }
        }
    }
    class MathHelper(Noctiflux.Scripting.IJobLog logger) {
        static readonly Dictionary<string,double> units = new() {
            ["mbps"]=1e6, ["kbps"]=1e3, ["kb"]=1e3, ["mb"]=1e6, ["gb"]=1e9, ["tb"]=1e12,
            ["kib"]=1024, ["mib"]=1048576, ["gib"]=1073741824, ["tib"]=1099511627776
        };
        const string range = @"^(\\d+(?:\\.\\d+)?)(><|<>)(\\d+(?:\\.\\d+)?)$";
        public bool IsMathOperation(string comparison) {
            if (string.IsNullOrWhiteSpace(comparison)) return false;
            comparison = comparison.Trim();
            if (Regex.IsMatch(comparison, range)) return true;
            foreach (string unit in units.Keys)
                if (comparison.EndsWith(unit, StringComparison.InvariantCultureIgnoreCase))
                    comparison = comparison[..^unit.Length].Trim();
            return !Regex.IsMatch(comparison, "[a-zA-Z]") && (comparison.StartsWith("<") || comparison.StartsWith(">") || comparison.StartsWith("="));
        }
        public bool IsTrue(string operation, string value) => IsTrue(operation, Convert.ToDouble(value));
        public bool IsFalse(string operation, string value) => !IsTrue(operation, value);
        public bool IsFalse(string operation, double value) => !IsTrue(operation, value);
        public bool IsTrue(string operation, double value) {
            var match = Regex.Match(operation, range);
            if (match.Success) {
                var low = double.Parse(match.Groups[1].Value);
                var high = double.Parse(match.Groups[3].Value);
                bool outside = match.Groups[2].Value == "<>";
                bool result = outside ? value < low || value > high : value >= low && value <= high;
                logger?.Info($"{(outside ? "NotBetween" : "Between")}: {value} is{(outside == result ? " NOT" : "")} between {low} and {high}");
                return result;
            }
            string op = new[]{"<=", ">=", "==", "!=", "<", ">", "="}.FirstOrDefault(x => operation.Length > x.Length && operation.StartsWith(x));
            double target;
            if (op == null) {
                if (!double.TryParse(operation, out target)) return false;
            } else {
                string operand = operation[op.Length..].Trim();
                target = Convert.ToDouble(AdjustComparisonValue(operand));
            }
            var (label, relation, success) = op switch {
                "<=" => ("LessOrEqual","less or equal to",value <= target),
                ">=" => ("GreaterOrEqual","greater or equal to",value >= target),
                "<" => ("LessThan","less than",value < target),
                ">" => ("GreaterThan","greater than",value > target),
                "!=" => ("NotEqual","equal to",Math.Abs(value-target) > 0.01),
                _ => (op == null ? "NumberEquals" : "Equal","equal to",Math.Abs(value-target) < 0.01)
            };
            string negative = (op == "!=" ? success : !success) ? " NOT" : "";
            logger?.Info($"{label}: {value} is{negative} {relation} {target}" + (relation == "equal to" ? $" with tolerance {0.01}" : ""));
            return success;
        }
        static string AdjustComparisonValue(string value) {
            foreach (var unit in units) {
                if (value.EndsWith(unit.Key, StringComparison.CurrentCultureIgnoreCase) &&
                    double.TryParse(value[..^unit.Key.Length], out double number))
                    return (number * unit.Value).ToString(CultureInfo.InvariantCulture);
            }
            return value;
        }
    }

    class CheckSumHelper {
        public string MD5(string text) => MD5(Encoding.UTF8.GetBytes(text));
        public string MD5(byte[] data) => Convert.ToHexStringLower(System.Security.Cryptography.MD5.HashData(data));
        public string MD5File(string path) {
            using var stream = File.OpenRead(path);
            return Convert.ToHexStringLower(System.Security.Cryptography.MD5.HashData(stream));
        }
        public string SHA1(string text) => SHA1(Encoding.UTF8.GetBytes(text));
        public string SHA1(byte[] data) => Convert.ToHexStringLower(System.Security.Cryptography.SHA1.HashData(data));
        public string SHA1File(string path) {
            using var stream = File.OpenRead(path);
            return Convert.ToHexStringLower(System.Security.Cryptography.SHA1.HashData(stream));
        }
        public string SHA256(string text) => SHA256(Encoding.UTF8.GetBytes(text));
        public string SHA256(byte[] data) => Convert.ToHexStringLower(System.Security.Cryptography.SHA256.HashData(data));
        public string SHA256File(string path) {
            using var stream = File.OpenRead(path);
            return Convert.ToHexStringLower(System.Security.Cryptography.SHA256.HashData(stream));
        }
        public string SHA512(string text) => SHA512(Encoding.UTF8.GetBytes(text));
        public string SHA512(byte[] data) => Convert.ToHexStringLower(System.Security.Cryptography.SHA512.HashData(data));
        public string SHA512File(string path) {
            using var stream = File.OpenRead(path);
            return Convert.ToHexStringLower(System.Security.Cryptography.SHA512.HashData(stream));
        }
    }
    class FileHelper {
        public static bool CreateDirectoryIfNotExists(Noctiflux.Scripting.IJobLog logger, string directory) {
            if (string.IsNullOrEmpty(directory)) return false;
            var info = new DirectoryInfo(directory);
            if (info.Exists) return true;
            if (OperatingSystem.IsWindows()) info.Create();
            else CreateLinuxDir(logger, info);
            // The reference returns the original DirectoryInfo's cached existence value.
            return info.Exists;
        }
        public static bool CreateLinuxDir(Noctiflux.Scripting.IJobLog logger, DirectoryInfo di) {
            if (di.Exists) return true;
            if (di.Parent is DirectoryInfo parent && !parent.Exists && !CreateLinuxDir(logger, parent))
                return false;
            logger?.Info("Creating folder: " + di.FullName);
            try {
                Directory.CreateDirectory(di.FullName);
                return ChangeOwner(logger, di.FullName);
            } catch (Exception e) when (e is IOException or UnauthorizedAccessException) {
                logger?.Error("Failed creating directory: " + di.FullName + " -> " + e.Message);
                return false;
            }
        }
        public static bool DontSetPermissions { get; set; }
        public static int Permissions { get; set; }
        public static int PermissionsFolders { get; set; }
        public static bool SetPermissions(Noctiflux.Scripting.IJobLog logger, string filePath, bool recursive = true,
                                          bool file = false, int? permissions = null) {
            if (DontSetPermissions) {
                logger?.Info("SetPermissions is turned off, skipping");
                return true;
            }
            if (OperatingSystem.IsWindows() || OperatingSystem.IsMacOS()) return true;
            if (!(file ? File.Exists(filePath) : Directory.Exists(filePath))) {
                logger?.Warn((file ? "File" : "Directory") + " does not exist, cannot set permissions: " + filePath);
                return false;
            }
            if (!file && !filePath.EndsWith(Path.DirectorySeparatorChar)) filePath += Path.DirectorySeparatorChar;
            int mode = permissions is >= 1 and <= 777 ? permissions.Value : file ? Permissions : PermissionsFolders;
            var start = new ProcessStartInfo("chmod") { UseShellExecute = false, RedirectStandardError = true };
            if (!file && recursive) start.ArgumentList.Add("-R");
            start.ArgumentList.Add("--");
            start.ArgumentList.Add(mode.ToString(CultureInfo.InvariantCulture));
            start.ArgumentList.Add(filePath);
            try {
                using var process = Process.Start(start);
                var error = process.StandardError.ReadToEnd();
                process.WaitForExit();
                if (process.ExitCode == 0) {
                    logger?.Info($"Permissions [{mode}] set on {(file ? "file" : "folder")}: {filePath}");
                    return true;
                }
                logger?.Warn("Failed setting permissions: " + filePath + " => " + error);
            } catch (Exception e) {
                logger?.Warn("Failed setting permissions: " + filePath + " => " + e.Message);
            }
            return false;
        }
        public static bool DontChangeOwner { get; set; }
        public static void SaveFile(Noctiflux.Scripting.IJobLog logger, string file, byte[] data) {
            File.WriteAllBytes(file, data);
            if (!OperatingSystem.IsWindows()) ChangeOwner(logger, file, file: true);
        }
        public static void ExtractFile(Noctiflux.Scripting.IJobLog logger, string file, string destination) {
            System.IO.Compression.ZipFile.ExtractToDirectory(file, destination);
            if (!OperatingSystem.IsWindows()) ChangeOwner(logger, destination);
        }
        public static bool ChangeOwner(Noctiflux.Scripting.IJobLog logger, string filePath, bool recursive = true,
                                       bool file = false, string ownerGroup = null) {
            if (DontChangeOwner) {
                logger?.Info("ChangeOwner is turned off, skipping");
                return true;
            }
            if (OperatingSystem.IsWindows() || OperatingSystem.IsMacOS()) return true;
            if (!file && !filePath.EndsWith(Path.DirectorySeparatorChar)) filePath += Path.DirectorySeparatorChar;
            if (!filePath.Contains("Runner-"))
                logger?.Info("Changing owner on " + (file ? "file: " : "folder: ") + filePath);
            string Identity(string variable, string fallback) =>
                Environment.GetEnvironmentVariable(variable) is { Length: > 0 } value ? value : fallback;
            if (string.IsNullOrWhiteSpace(ownerGroup))
                ownerGroup = Identity("PUID", "nobody") + ":" + Identity("PGID", "nogroup");
            var start = new ProcessStartInfo("chown") { UseShellExecute = false, RedirectStandardError = true };
            if (recursive && !file) start.ArgumentList.Add("-R");
            start.ArgumentList.Add("--");
            start.ArgumentList.Add(ownerGroup);
            start.ArgumentList.Add(filePath);
            try {
                using var process = Process.Start(start);
                var error = process.StandardError.ReadToEnd();
                process.WaitForExit();
                if (process.ExitCode == 0) return true;
                logger?.Warn("Failed changing owner: " + filePath + " => " + error);
            } catch (Exception e) {
                logger?.Warn("Failed changing owner: " + filePath + " => " + e.Message);
            }
            return false;
        }
        public static UnixFileMode ConvertLinuxPermissionsToUnixFileMode(int linuxPermissions) {
            if (linuxPermissions < 0 || linuxPermissions > 777) return UnixFileMode.None;
            int mode = 0;
            for (int shift = 0; shift <= 6; shift += 3) {
                int digit = linuxPermissions % 10;
                if (digit <= 7) mode |= digit << shift;
                linuxPermissions /= 10;
            }
            return (UnixFileMode)mode;
        }
        public static bool IsSystemDirectory(string path) {
            if (string.IsNullOrWhiteSpace(path)) return false;
            var full = new DirectoryInfo(path).FullName;
            const StringComparison comparison = StringComparison.OrdinalIgnoreCase;
            var platform = Environment.OSVersion.Platform;
            if (platform == PlatformID.Win32NT) {
                Environment.SpecialFolder[] folders = [Environment.SpecialFolder.System,
                    Environment.SpecialFolder.ProgramFiles, Environment.SpecialFolder.ProgramFilesX86];
                return folders.Any(folder => full.Equals(Environment.GetFolderPath(folder), comparison));
            }
            string[] roots = platform switch {
                PlatformID.Unix => ["/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/opt",
                                    "/proc", "/run", "/sbin", "/srv", "/sys", "/usr", "/var"],
                PlatformID.MacOSX => ["/Applications", "/Library", "/System", "/Users", "/Volumes"],
                _ => []
            };
            return roots.Any(root => full.Equals(root, comparison) ||
                                     full.StartsWith(root + Path.DirectorySeparatorChar, comparison));
        }
        public long GetDirectorySize(string path) {
            try {
                return new DirectoryInfo(path).EnumerateFiles("*.*", SearchOption.AllDirectories).Sum(file => file.Length);
            } catch { return 0; }
        }

        private static char Separator(string filename) {
            var slash = filename.Contains('/');
            var backslash = filename.Contains((char)92);
            return slash == backslash ? Path.DirectorySeparatorChar : slash ? '/' : (char)92;
        }
        public static string GetDirectory(string path) {
            var index = path.LastIndexOf(Separator(path));
            return index < 0 ? "" : path[..index];
        }
        public static string GetShortFileName(string path) {
            return path[(path.LastIndexOf(Separator(path)) + 1)..];
        }
        public static string GetSafeFileName(string filename) =>
            Regex.Replace(Path.GetFileName(filename), "[^a-zA-Z0-9._]+", "").TrimStart('.');
        public static string InsertBeforeExtension(string filename, string textToInsert) =>
            Path.Combine(Path.GetDirectoryName(filename) ?? "",
                         Path.GetFileNameWithoutExtension(filename) + textToInsert + Path.GetExtension(filename));
        public static string Combine(string path1, string path2, params string[] additionalPaths) {
            char slash = '/', backslash = (char)92;
            char separator = !path1.Contains(slash) && path1.Contains(backslash) ? backslash : slash;
            var result = new StringBuilder(path1.TrimEnd(slash, backslash));
            void Append(string part) {
                if (!string.IsNullOrEmpty(part))
                    result.Append(separator).Append(part.TrimStart(slash, backslash));
            }
            Append(path2);
            if (additionalPaths != null)
                foreach (var part in additionalPaths) Append(part);
            return result.ToString();
        }
        public static string GetExtension(string path) => Path.GetExtension(path) ?? "";
        public static string ChangeExtension(string fileName, string newExtension) {
            ArgumentNullException.ThrowIfNull(fileName);
            var extension = newExtension[0] == '.' ? newExtension : "." + newExtension;
            int dot = fileName.LastIndexOf('.');
            return (dot < 0 ? fileName : fileName[..dot]) + extension;
        }
        public static string GetDirectoryName(string path) {
            var parts = path.Split((char)92, '/');
            return parts.Length > 1 ? parts[^2] : parts[0];
        }
        public static bool IsUrl(string path) =>
            Regex.IsMatch(path ?? "", "^http(s)?://", RegexOptions.IgnoreCase | RegexOptions.CultureInvariant);
        public static string GetShortFileNameWithoutExtension(string filename) {
            if (string.IsNullOrEmpty(filename)) return "";
            var name = GetShortFileName(filename);
            var dot = name.LastIndexOf('.');
            return dot < 0 ? "" : name[..dot];
        }
    }
    class StringHelper(Noctiflux.Scripting.IJobLog _logger) {
        public bool Silent { get; set; }
        public static bool IsRegex(string input) => input.StartsWith('/') && input.EndsWith('/') && input.Length > 2;
        public bool Matches(string matchExpression, object value) {
            if (value is JsonElement json) {
                if (json.ValueKind is JsonValueKind.True or JsonValueKind.False) value = json.GetBoolean();
                else if (json.ValueKind == JsonValueKind.Null) value = null;
            }
            if (value is bool flag) {
                if (matchExpression is "1" or "^0") return flag;
                if (matchExpression is "0" or "^1") return !flag;
                value = flag.ToString().ToLowerInvariant();
            }
            return Matches(matchExpression, value.ToString());
        }
        public bool Matches(string matchExpression, string value) {
            var expression = matchExpression?.Trim() ?? "";
            var subject = value?.Trim() ?? "";
            bool negate = expression.StartsWith('!');
            if (negate) expression = expression[1..];
            const StringComparison comparison = StringComparison.InvariantCultureIgnoreCase;
            string displayed = expression;
            string relation;
            bool found;
            if (subject.Contains(expression, comparison)) { found = true; relation = " contains "; }
            else if (expression.StartsWith('*') && expression.EndsWith('*')) {
                expression = expression.Substring(1, expression.Length - 2);
                found = subject.Contains(expression, comparison); relation = " contains ";
            } else if (expression.EndsWith('*')) {
                expression = expression[..^1]; found = subject.StartsWith(expression, comparison); relation = " starts with ";
            } else if (expression.StartsWith('*')) {
                expression = expression[1..]; found = subject.EndsWith(expression, comparison); relation = " ends with ";
            } else if (expression.StartsWith('=')) {
                expression = expression[1..]; found = subject.Equals(expression, comparison); relation = " equals";
            } else if ((expression.ToLowerInvariant(), subject) is ("true","1") or ("false","0") or ("1","true") or ("0","false")) {
                if (!Silent) _logger?.Info("Boolean match found");
                return !negate;
            } else if (IsRegex(expression)) {
                expression = expression[1..^1];
                try { found = Regex.IsMatch(subject, expression, RegexOptions.IgnoreCase | RegexOptions.CultureInvariant); }
                catch (ArgumentException) { return negate; }
                relation = " matches pattern ";
                if (!Silent) _logger?.Info($"Match found: '{subject}'{relation}'{expression}'" + (negate ? " (negated)" : ""));
                return found != negate;
            } else return negate;
            if (found && !Silent) _logger?.Info($"Match found: '{subject}'{relation}'{displayed}'" + (negate ? " (negated)" : ""));
            return found != negate;
        }
    }
}
""")


def sdk():
    return os.environ.get("NOCTIFLUX_DOTNET_SDK") or shutil.which("dotnet")


def authored_working_selection(code):
    """Read a path literal or authored template without evaluating C# source."""
    literal = r'@"(?:[^"\r\n]|"")*"|"(?:[^"\\\r\n]|\\(?:["\\bfnrt]|u[0-9a-fA-F]{4}))*"'
    replacement = (r"Job\s*\.\s*ReplaceVariables\s*\(\s*(" + literal
                   + r")\s*(?:,\s*(?:stripMissing\s*:\s*)?(?:true|false)\s*)?\)")
    expression = rf"(?:{literal}|{replacement})"
    identifier = r"[A-Za-z_][A-Za-z_0-9]*"
    match = re.fullmatch(
        rf"\s*(?:(?:var|string)\s+(?P<variable>{identifier})\s*=\s*(?P<value>{expression})\s*;\s*)?"
        rf"Job\s*\.\s*SetWorkingFile\s*\(\s*(?P<argument>{expression}|{identifier})"
        r"\s*(?:,\s*(?:dontDeletePrevious\s*:\s*)?(?:true|false)\s*)?\)\s*;\s*"
        r"return\s+(?P<output>[1-9][0-9]{0,2})\s*;\s*", code,
    )
    if not match:
        return None
    if match["variable"] and match["variable"] != match["argument"]:
        return None
    value = match["value"] or match["argument"]
    expanded = re.fullmatch(replacement, value)
    source = expanded[1] if expanded else value
    if not re.fullmatch(literal, source):
        return None
    path = source[2:-1].replace('""', '"') if source.startswith('@') else json.loads(source, strict=False)
    return path, int(match["output"]), expanded is not None


def supports(model, *, minimum_outputs=1):
    from native_shell import supported_model
    return bool(sdk() and supported_model(model, 4, minimum_outputs=minimum_outputs))


def run_function(command, project, events, on_progress, on_step_info, notify, cancelled, *, timeout=300):
    observe = on_progress is not None or on_step_info is not None or notify is not None
    if not observe and cancelled is None:
        return subprocess.run(command, cwd=project, capture_output=True, text=True, timeout=timeout)
    from native_plugins import forward_step_info, host_events, kill_process_group

    def send_updates(batch):
        percent = None
        for event in batch:
            if "progress" in event:
                percent = event["progress"]
            elif "stepInfo" in event and on_step_info:
                forward_step_info(event, on_step_info)
            elif "statistic" in event and notify:
                notify(event["statistic"], event["name"], event["value"])
            elif "severity" in event and notify:
                notify("notify", event["title"], [event["severity"], event["message"]])
        if percent is not None and on_progress:
            on_progress(percent)

    if cancelled and cancelled():
        raise InterruptedError("Processing cancelled")
    events.touch()
    deadline = time.monotonic() + timeout
    with (events.open("rb") as updates,
          tempfile.TemporaryFile(mode="w+", errors="replace") as output,
          tempfile.TemporaryFile(mode="w+", errors="replace") as errors,
          subprocess.Popen(command, cwd=project, stdout=output, stderr=errors,
                           start_new_session=os.name == "posix") as process):
        try:
            while True:
                if cancelled and cancelled():
                    raise InterruptedError("Processing cancelled")
                if process.poll() is not None:
                    if observe:
                        send_updates(host_events(updates))
                    break
                if observe:
                    send_updates(islice(host_events(updates), 128))
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                try:
                    process.wait(timeout=min(.1, remaining))
                except subprocess.TimeoutExpired:
                    pass
        except BaseException:
            kill_process_group(process)
            raise
        output.seek(0)
        errors.seek(0)
        return subprocess.CompletedProcess(command, process.returncode, output.read(), errors.read())


CSHARP_TOKEN = re.compile(
    r"""//[^\r\n]*|/\*[\s\S]*?\*/|'(?:[^'\\\r\n]|\\[^\r\n])*'|"""
    r'(?P<raw>"{3,})[\s\S]*?(?P=raw)|@"(?:[^"]|"")*"|"(?:[^"\\\r\n]|\\[^\r\n])*"'
)


def expand_named_code(code, variables):
    from native_variables import TOKEN, format_value, lookup

    def expand_string(match):
        text = match[0]
        if (text.startswith(("/", "'")) or match["raw"] or
                code[max(0, match.start()-2):match.start()].endswith("$")):
            return text
        def substitute(field):
            value = lookup(variables, field[1])
            if value is None:
                return field[0]
            value = format_value(value, field[2] or "")
            return value.replace('"', '""') if text.startswith('@') else json.dumps(value, ensure_ascii=False)[1:-1]
        return TOKEN.sub(substitute, text)

    return CSHARP_TOKEN.sub(expand_string, code)


def execute(model, variables, working_dir, log, notify=None, *, original_file=None, working_file=None, reported_original=None,
            sizes=(0, 0), original_directory=False, working_directory=False, identities=None, local_root=None, previous_log=(), on_log_entry=None, file_properties=None, thumbnail_set=False, on_progress=None, on_step_info=None, cancelled=None, named=False, on_working_file=None, on_working_state=None):
    if not supports(model, minimum_outputs=0 if named else 1):
        raise ValueError("C# function requires a matching installed .cs file and a .NET 10 SDK")
    from native_files import script_mapping_rules
    from native_variables import assign_workflow_value, workflow_items

    values = {}
    for key, value in workflow_items(variables):
        try:
            json.dumps(value, allow_nan=False)
        except (ValueError, TypeError):
            continue
        values[key] = value
    with tempfile.TemporaryDirectory(prefix="noctiflux-csharp-") as directory:
        project = Path(directory)
        (project / "Function.csproj").write_text(PROJECT)
        code = model["code"]
        if named:
            code = expand_named_code(code, variables)
        (project / "Program.cs").write_text(HOST.replace("__FUNCTION_BODY__", code), encoding="utf-8")
        initial, result = project / "input.json", project / "result.json"
        events = project / "events.jsonl"
        initial.write_text(json.dumps(values))
        identity_file = project / "identities.json"
        from plugins import CATALOG
        plugin_names = ["Audio", "Basic", "Image", "Video"]
        plugin_names.extend(label.removeprefix("Plugin · ") for label in CATALOG)
        from native_variables import STARTED_AT, Int64, Single, Double
        from native_media import VideoTimeSpan
        numeric_types = {VideoTimeSpan:"timespan", Int64:"long", Single:"float", Double:"double", float:"double"}
        def typed_paths(value, path=""):
            if type(value) in numeric_types:
                yield path, numeric_types[type(value)]
            elif isinstance(value, (dict, list, tuple)):
                items = value.items() if isinstance(value, dict) else enumerate(value)
                for key, child in items:
                    segment = str(key).replace("~", "~0").replace("/", "~1")
                    yield from typed_paths(child, path + "/" + segment)
        initial_types = dict(typed_paths(values))
        now = time.monotonic_ns()
        elapsed = now - variables.get(STARTED_AT, now)
        started_ticks = 621355968000000000 + (time.time_ns() - elapsed) // 100
        from native_convert import image_helper
        from native_media import in_docker
        mappings = [{"Key": source, "Value": dest} for source, dest in script_mapping_rules().items()]
        identity_file.write_text(json.dumps({"IsDocker": in_docker(), **(identities or {}), "PluginNames": plugin_names, "PreviousLog": previous_log,
                                             "ArchiveLister":[sys.executable, str(Path(__file__).with_name("native_book.py").resolve())],
                                             "NumericTypes": initial_types, "AgentMappings": mappings or None,
                                             "ImageEncoder": list(map(str, image_helper())), "ThumbnailSet": thumbnail_set, "FileProperties": file_properties or {}, "StartedAtUtcTicks": started_ticks}))
        working = str(working_file or variables.get("file.path") or "")
        original = str(reported_original or original_file or variables.get("file.original.path") or working)
        temp = Path(original_file).resolve().parent if original_file else Path(variables.get("temp") or working_dir).resolve()
        context = [original, working, str(variables.get("libraryFile.Name") or original),
                   str(temp),
                   str(sizes[0]), str(sizes[1]), "1" if original_directory else "0", "1" if working_directory else "0"]
        runner_uid = (identities or {}).get("RunnerUid")
        with host_workspace(temp, os.environ.get("TempPathHost"), runner_uid, local_root):
            command = [sdk(), "run", "--project", str(project / "Function.csproj")]
            if on_progress is not None or on_step_info is not None or notify is not None or cancelled is not None:
                command.append("--disable-build-servers")
            command += ["--", str(initial), str(result), str(Path(working_dir).resolve()), str(events),
                        "1" if notify else "0", *context, str(identity_file), "1" if on_progress else "0",
                        "1" if on_step_info else "0"]
            process = run_function(command, project, events, on_progress, on_step_info, notify, cancelled)
        if events.is_file():
            with events.open() as stream:
                for line in stream:
                    entry = json.loads(line)
                    if "progress" in entry or "stepInfo" in entry or "statistic" in entry or "severity" in entry:
                        continue
                    if "imageLog" in entry:
                        log(entry["imageLog"])
                    elif "log" in entry:
                        if on_log_entry is None:
                            log(entry["log"])
                        else:
                            on_log_entry(entry["log"], entry["history"])
                    elif "propertyName" in entry and notify:
                        notify("set", entry["propertyName"], entry["value"])
                    elif "tags" in entry and notify:
                        notify("replace-tags" if entry["replace"] else "append-tags", None, entry["tags"])
                    elif "thumbnail" in entry and notify:
                        notify("set-thumbnail", None, entry["thumbnail"])
                    elif "traits" in entry and notify:
                        notify("set-traits", None, entry["traits"])
                    elif "metaReference" in entry and notify:
                        notify("set-meta-reference", None, entry["metaReference"])
                    elif "mimeType" in entry and notify:
                        notify("set-output-mime", None, entry["mimeType"])
                    elif "originalSize" in entry and notify:
                        notify("set-original-size", None, entry["originalSize"])
                    elif "displayName" in entry and notify:
                        notify("set-display-name", None, entry["displayName"])
        if process.returncode or not result.is_file():
            diagnostic = process.stderr or process.stdout or "C# function failed"
            if process.stderr.strip() == "The build failed. Fix the build errors and run again.":
                errors = []
                for line in process.stdout.splitlines():
                    if not re.search(r": error [A-Z]+\d+:", line):
                        continue
                    if line.endswith(".csproj]"):
                        line = line.rsplit(" [", 1)[0]
                    if "Function.cs(" in line:
                        line = "(" + line.rsplit("Function.cs(", 1)[1]
                    errors.append(line)
                if errors:
                    diagnostic = "\n".join(dict.fromkeys(errors))
            raise ValueError(diagnostic.strip()[-4000:])
        data = json.loads(result.read_text())
    if identities is not None:
        identities.update(data["identities"])
    for key in values.keys() - data["Variables"].keys():
        variables.pop(key, None)
    numeric_classes = {"long":Int64, "float":Single, "double":Double}
    result = data["Variables"]
    changed_types = set()
    for path in initial_types.keys() | data["numericTypes"].keys():
        segments = [part.replace("~1", "/").replace("~0", "~") for part in path[1:].split("/")]
        kind = data["numericTypes"].get(path)
        if initial_types.get(path) != kind:
            changed_types.add(segments[0])
        if kind:
            parent = result
            for part in segments[:-1]:
                parent = parent[int(part) if isinstance(parent, list) else part]
            key = int(segments[-1]) if isinstance(parent, list) else segments[-1]
            if kind == "timespan":
                parent[key] = str.__new__(VideoTimeSpan, parent[key])
            else:
                parent[key] = numeric_classes[kind](parent[key])
    for key, value in result.items():
        if key in changed_types or key not in values or json.dumps(value, sort_keys=True) != json.dumps(values[key], sort_keys=True):
            assign_workflow_value(variables, key, value)
    if data["output"] < 0 and data.get("FailureReason"):
        raise ValueError(data["FailureReason"])
    if 0 <= data["output"] and (named or data["output"] <= model["outputs"]):
        selected = data.get("SelectedWorkingFile")
        keep = data["KeepPreviousWorkingFile"]
        if on_working_state and (selected or data.get("WorkingFileReset")):
            on_working_state(selected, keep, (data["WorkingFileSize"], data["LastValidWorkingFileSize"]))
        if on_working_file and selected:
            on_working_file(selected, keep)
    return data["output"]
