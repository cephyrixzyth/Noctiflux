using System.Text.Json;
using Lingua;

var codes = new Dictionary<Language, string>
{
    [Language.English] = "eng",
    [Language.German] = "deu",
    [Language.French] = "fra",
    [Language.Spanish] = "spa",
    [Language.Italian] = "ita",
    [Language.Russian] = "rus",
    [Language.Japanese] = "jpn",
    [Language.Korean] = "kor",
    [Language.Chinese] = "zho"
};

var detector = new Lazy<LanguageDetector>(() => LanguageDetectorBuilder.FromLanguages(codes.Keys.ToArray()).Build());

string? Detect(string input)
{
    var text = new string(input
        .Select(character => char.IsLetter(character) || char.IsWhiteSpace(character) ? character : ' ')
        .ToArray()).Trim();
    if (text.Count(char.IsLetter) < 5)
        return null;

    var confidence = detector.Value.ComputeLanguageConfidenceValues(text).ToArray();
    if (confidence.Length == 0)
        return null;

    var (bestLanguage, bestScore) = confidence[0];
    var runnerUp = confidence.Length > 1 ? confidence[1].Value : 0;
    return bestScore >= 0.8 && bestScore - runnerUp >= 0.15
        ? codes.GetValueOrDefault(bestLanguage)
        : null;
}

var input = Console.In.ReadToEnd();
if (args is ["--batch"])
{
    var items = JsonSerializer.Deserialize<string[]>(input) ?? [];
    Console.WriteLine(JsonSerializer.Serialize(items.Select(Detect)));
}
else
{
    Console.WriteLine(JsonSerializer.Serialize(Detect(input)));
}
