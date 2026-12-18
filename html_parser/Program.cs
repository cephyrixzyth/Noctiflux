using HtmlAgilityPack;
using System.Text.Json;
using System.Text.RegularExpressions;

try
{
    var document = new HtmlDocument();
    document.LoadHtml(Console.In.ReadToEnd());
    var baseUrl = args[1].Length == 0 ? null : new Uri(args[1]);
    bool images = args[0] == "images";
    string[] attributes = images ? ["src","content"] : ["href"];
    var items = new List<string>();
    var nodes = document.DocumentNode.SelectNodes(images ? "//img" : "//a");
    if (nodes != null)
        foreach (var node in nodes)
            foreach (var attribute in attributes)
            {
                var value = node.GetAttributeValue(attribute, "");
                if (value.Length == 0) continue;
                if (value.StartsWith("http", StringComparison.OrdinalIgnoreCase)) items.Add(value);
                else if (baseUrl != null && Uri.TryCreate(value, UriKind.Relative, out var relative))
                    items.Add(new Uri(baseUrl, relative).ToString());
            }
    var pattern = args[2];
    if (!string.IsNullOrWhiteSpace(pattern))
    {
        Regex? regex = null;
        try { regex = new Regex(pattern,RegexOptions.IgnoreCase | RegexOptions.CultureInvariant); }
        catch (ArgumentException) { }
        items.RemoveAll(item => regex?.IsMatch(item) != true &&
            !pattern.ToLowerInvariant().Contains(item,StringComparison.InvariantCultureIgnoreCase));
    }
    Console.Write(JsonSerializer.Serialize(items));
    return 0;
}
catch (Exception error)
{
    Console.Error.Write(error.Message);
    return 1;
}
