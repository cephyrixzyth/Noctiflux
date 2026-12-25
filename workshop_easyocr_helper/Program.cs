using System.Text.Json;
using EasyOcrSharp.Services;

if (args.Length != 2)
{
    Console.Error.WriteLine("Usage: WorkshopEasyOcr <image> <language>");
    return 2;
}

try
{
    await using var ocr = new EasyOcrService();
    var result = await ocr.ExtractTextFromImage(args[0], [args[1]]);
    var lines = result.Lines.Select(line => new object[] { line.Text, line.Confidence });
    Console.WriteLine(JsonSerializer.Serialize(lines));
    return 0;
}
catch (Exception error)
{
    Console.Error.WriteLine(error.Message);
    return 1;
}
