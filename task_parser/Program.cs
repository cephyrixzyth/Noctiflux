using System;
using System.Text.Json;
using Acornima;

var source = Console.In.ReadToEnd();
var options = new ParserOptions
{
    EcmaVersion = EcmaVersion.Latest,
    ExperimentalESFeatures = ExperimentalESFeatures.All,
};
string? diagnostic = null;
try
{
    _ = new Parser(options).ParseModule(source, "Script");
}
catch (ParseErrorException error)
{
    diagnostic = error.Message;
}
Console.WriteLine(JsonSerializer.Serialize(diagnostic));
