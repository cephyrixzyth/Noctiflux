using System.Text;
using UglyToad.PdfPig;
using System.Text.RegularExpressions;

static bool Matches(string expression, string subject)
{
    const StringComparison comparison = StringComparison.InvariantCultureIgnoreCase;
    string pattern = expression.Trim();
    string value = subject.Trim();
    bool negate = pattern.StartsWith('!');
    if (negate) pattern = pattern[1..];

    bool match = value.Contains(pattern, comparison);
    if (!match)
    {
        if (pattern.StartsWith('*') && pattern.EndsWith('*'))
            match = value.Contains(pattern.Substring(1, pattern.Length - 2), comparison);
        else if (pattern.EndsWith('*'))
            match = value.StartsWith(pattern[..^1], comparison);
        else if (pattern.StartsWith('*'))
            match = value.EndsWith(pattern[1..], comparison);
        else if (pattern.StartsWith('='))
            match = value.Equals(pattern[1..], comparison);
        else if (pattern.Length > 2 && pattern.StartsWith('/') && pattern.EndsWith('/'))
        {
            try { match = Regex.IsMatch(value, pattern[1..^1], RegexOptions.IgnoreCase | RegexOptions.CultureInvariant); }
            catch (ArgumentException) { match = false; }
        }
        else
            match = (pattern.ToLowerInvariant(), value) is ("true","1") or ("false","0") or ("1","true") or ("0","false");
    }
    return match != negate;
}

try
{
    using var document = PdfDocument.Open(args[0]);
    var text = new StringBuilder();
    foreach (var page in document.GetPages())
        if (!string.IsNullOrWhiteSpace(page.Text))
            text.AppendLine(page.Text);
    if (args.Length == 3 && args[2] == "matches")
    {
        try { Console.Write(Matches(args[1], text.ToString()) ? "1" : "2"); }
        catch (ArgumentException error)
        {
            Console.Error.Write("Failed checking PDF contains text: " + error.Message);
            return 1;
        }
    }
    else if (args.Length == 2)
        Console.Write(text.ToString().Contains(args[1], StringComparison.InvariantCultureIgnoreCase) ? "1" : "2");
    else
        Console.Write(text);
    return 0;
}
catch (Exception error)
{
    Console.Error.Write("Failed extracting text from PDF: " + error.Message);
    return 1;
}
