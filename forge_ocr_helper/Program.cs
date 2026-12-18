using System.Text.Json;
using WeCantSpell.Hunspell;

var options = new JsonSerializerOptions(JsonSerializerDefaults.Web);
var rules = JsonSerializer.Deserialize<ConfidenceRules>(
    File.ReadAllText(Path.Combine(AppContext.BaseDirectory, "ConfidenceRules.json")), options)!;
var checker = new ConfidenceChecker(rules);
var items = JsonSerializer.Deserialize<OcrSample[]>(Console.In.ReadToEnd(), options) ?? [];
Console.WriteLine(JsonSerializer.Serialize(items.Select(checker.Evaluate), options));

sealed record OcrSample(string Text, string Language, string[] Dictionaries);
sealed record Confidence(bool Confident, string Summary);
sealed record ConfidenceRules(
    string[] FillerWords,
    string[] AllowedWords,
    string VowelCharacters,
    string NumericPunctuation,
    string UnexpectedControls,
    string Punctuation,
    string Separators,
    string WordTrim);

sealed class ConfidenceChecker(ConfidenceRules rules)
{
    private readonly HashSet<string> knownTerms = new(rules.FillerWords.Concat(rules.AllowedWords),
                                                       StringComparer.OrdinalIgnoreCase);
    private readonly Dictionary<string, WordList> loaded = new(StringComparer.Ordinal);

    public Confidence Evaluate(OcrSample sample)
    {
        if (string.IsNullOrWhiteSpace(sample.Text))
            return new(false, "No text detected.");
        var text = sample.Text.Replace("\r\n", "\n").Replace('\r', '\n').Trim();
        if (text.Length is < 2 or > 180)
            return new(false, $"Text length is outside the expected subtitle range ({text.Length} characters).");
        var lines = text.Split('\n', StringSplitOptions.TrimEntries | StringSplitOptions.RemoveEmptyEntries);
        if (lines.Length > 4)
            return new(false, $"Too many subtitle lines detected ({lines.Length}).");
        if (UsesAsianScript(text, sample.Language))
            return new(AsianPlausibility(text), "Asian script detected; using script plausibility instead of Latin dictionary words.");
        if (text.Any(rules.UnexpectedControls.Contains))
            return new(false, "Detected text contains control characters.");
        var words = text.Split(rules.Separators.ToCharArray(),
                               StringSplitOptions.TrimEntries | StringSplitOptions.RemoveEmptyEntries);
        if (words.Length is < 1 or > 20)
            return new(false, $"Unexpected word count ({words.Length}).");

        var dictionaries = sample.Dictionaries.Select(Load).ToArray();
        int usable = 0, uncertain = 0;
        var unknown = new List<string>();
        foreach (var item in words)
        {
            var word = item.Trim(rules.WordTrim.ToCharArray());
            if (word.Length == 0)
                continue;
            if (IsKnownWord(word, dictionaries))
            {
                usable++;
                continue;
            }
            uncertain++;
            if (IsPlausibleWord(word))
                usable++;
            else
                unknown.Add(word);
        }
        var confident = usable > 0 && uncertain <= Math.Max(1, words.Length / 3);
        if (unknown.Count == 0)
            return new(confident, "All detected words are known or plausible.");
        var punctuation = unknown.Count > 12 ? ", ..." : "";
        return new(confident, $"Unknown or implausible words detected: {string.Join(", ", unknown.Take(12))}{punctuation} ({unknown.Count} total).");
    }

    private WordList Load(string file)
    {
        if (!loaded.TryGetValue(file, out var dictionary))
            loaded[file] = dictionary = WordList.CreateFromFiles(file);
        return dictionary;
    }

    private bool IsKnownWord(string word, WordList[] dictionaries) =>
        knownTerms.Contains(word)
        || (word.Length <= 6 && word.All(c => char.IsDigit(c) || rules.NumericPunctuation.Contains(c)))
        || dictionaries.Any(dictionary => dictionary.Check(word));

    private bool IsPlausibleWord(string word)
    {
        if (word.Length is < 2 or > 24 || !word.All(char.IsLetter))
            return false;
        if (word.Length > 3 && !word.Any(rules.VowelCharacters.Contains))
            return false;
        var repetitions = 1;
        for (var i = 1; i < word.Length; i++)
        {
            repetitions = word[i] == word[i - 1] ? repetitions + 1 : 1;
            if (repetitions > 4)
                return false;
        }
        return true;
    }

    private static bool IsAsian(char c) =>
        c is >= '\u3040' and <= '\u30ff' or >= '\u3400' and <= '\u4dbf'
          or >= '\u4e00' and <= '\u9fff' or >= '\uac00' and <= '\ud7af';

    private static bool UsesAsianScript(string text, string language)
    {
        string[] aliases = ["zh", "chi", "ja", "jpn", "ko", "kor"];
        return aliases.Any(prefix => language.StartsWith(prefix, StringComparison.OrdinalIgnoreCase)) || text.Any(IsAsian);
    }

    private bool AsianPlausibility(string text)
    {
        var asian = text.Count(IsAsian);
        var letters = text.Count(c => char.IsLetter(c) && !IsAsian(c));
        var symbols = text.Count(c => !char.IsLetterOrDigit(c) && !char.IsWhiteSpace(c)
                                     && !IsAsian(c) && !rules.Punctuation.Contains(c));
        return asian + letters > 0 && symbols <= Math.Max(3, (asian + letters) / 2) && !text.Any(char.IsControl);
    }
}
