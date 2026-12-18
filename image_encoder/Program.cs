using System;
using System.Linq;
using SixLabors.ImageSharp.Processing;
using SixLabors.ImageSharp;
using SixLabors.ImageSharp.Formats.Jpeg;
using SixLabors.ImageSharp.Formats.Png;
using SixLabors.ImageSharp.Formats.Webp;

if (args.Length == 2 && args[0] == "darkness")
{
    using var frame = Image.Load<SixLabors.ImageSharp.PixelFormats.Rgb24>(args[1]);
    long brightness = 0;
    frame.ProcessPixelRows(rows =>
    {
        for (var y = 0; y < rows.Height; y++)
            foreach (var pixel in rows.GetRowSpan(y))
                brightness += (pixel.R + pixel.G + pixel.B) / 3;
    });
    double average = (double)brightness / ((long)frame.Width * frame.Height);
    Console.Write((int)((255 - average) / 255 * 100));
    return 0;
}

if (args.Length == 1 && args[0] == "subtitle-track-match")
{
    var rows = System.Text.Json.JsonSerializer.Deserialize<string[][]>(Console.In.ReadToEnd());
    var title = rows[0][0];
    var language = rows[0][1];
    var comparison = StringComparison.InvariantCultureIgnoreCase;
    var messages = new System.Collections.Generic.List<string>();
    bool Select(string[] track)
    {
        var name = track[0] ?? "";
        if (!string.IsNullOrWhiteSpace(title))
        {
            bool regex = title.IndexOfAny(new[] {'?', '|', '^', '$', '*'}) >= 0;
            bool matched;
            try
            {
                matched = regex ? System.Text.RegularExpressions.Regex.IsMatch(name, title,
                    System.Text.RegularExpressions.RegexOptions.IgnoreCase) : name.Contains(title, comparison);
            }
            catch (ArgumentException)
            {
                messages.Add($"Warning: Failed matching regex '{title}' against value: {name}");
                return false;
            }
            if (!matched)
            {
                messages.Add($"Info: Title does not match '{title}' against value: {name}");
                return false;
            }
            if (regex) messages.Add($"Info: Title '{name}' does match");
        }
        if (string.IsNullOrWhiteSpace(language) || string.Equals(track[1], language, comparison)) return true;
        try
        {
            return System.Text.RegularExpressions.Regex.IsMatch(track[1], language,
                System.Text.RegularExpressions.RegexOptions.IgnoreCase);
        }
        catch (ArgumentException)
        {
            messages.Add($"Warning: Failed matching regex '{language}' against value: {name}");
            return false;
        }
    }
    var selected = rows.Skip(1).Select(Select).ToArray();
    Console.Write(System.Text.Json.JsonSerializer.Serialize(new { selected, messages }));
    return 0;
}

if (args.Length == 1 && args[0] == "audio-track-match")
{
    var rows = System.Text.Json.JsonSerializer.Deserialize<string[][]>(Console.In.ReadToEnd());
    var patterns = rows[0];
    var tests = patterns.Select<string, Func<string, bool>>(pattern =>
    {
        if (string.IsNullOrWhiteSpace(pattern)) return value => true;
        try
        {
            var regex = new System.Text.RegularExpressions.Regex(pattern,
                System.Text.RegularExpressions.RegexOptions.IgnoreCase);
            return value => !string.IsNullOrEmpty(value) && (regex.IsMatch(value)
                || (value.ToLower() == "hevc" && pattern.ToLower() == "h265"));
        }
        catch (ArgumentException) { return value => false; }
    }).ToArray();
    var results = rows.Skip(1).Select(row => tests.Select((test, i) => test(row[i])).All(result => result));
    Console.Write(System.Text.Json.JsonSerializer.Serialize(results));
    return 0;
}

if (args.Length == 1 && args[0] == "pattern-replace")
{
    var values = System.Text.Json.JsonSerializer.Deserialize<string[]>(Console.In.ReadToEnd());
    var name = values[0];
    for (int i = 1; i < values.Length; i += 2)
    {
        var pattern = values[i];
        var replacement = values[i + 1];
        try
        {
            name = System.Text.RegularExpressions.Regex.Replace(name,pattern,replacement,
                System.Text.RegularExpressions.RegexOptions.IgnoreCase);
        }
        catch (ArgumentException) { }
        name = name.Replace(pattern,replacement);
    }
    Console.Write(System.Text.Json.JsonSerializer.Serialize(name));
    return 0;
}

if (args.Length == 1 && args[0] == "folder-filter")
{
    var values = System.Text.Json.JsonSerializer.Deserialize<string[]>(Console.In.ReadToEnd());
    var pattern = values[0];
    try
    {
        Func<string, bool> matches;
        if (pattern.StartsWith("*"))
        {
            var expression = System.IO.Enumeration.FileSystemName.TranslateWin32Expression(pattern);
            matches = path => System.IO.Enumeration.FileSystemName.MatchesWin32Expression(
                expression, System.IO.Path.GetFileName(path), OperatingSystem.IsWindows() || OperatingSystem.IsMacOS());
        }
        else
        {
            var regex = new System.Text.RegularExpressions.Regex(pattern,
                System.Text.RegularExpressions.RegexOptions.IgnoreCase | System.Text.RegularExpressions.RegexOptions.CultureInvariant);
            matches = regex.IsMatch;
        }
        Console.Write(System.Text.Json.JsonSerializer.Serialize(values.Skip(1).Where(matches)));
        return 0;
    }
    catch (ArgumentException error)
    {
        Console.Error.Write(error.Message);
        return 1;
    }
}

if (args.Length == 1 && args[0] == "pattern-match")
{
    var values = System.Text.Json.JsonSerializer.Deserialize<string[]>(Console.In.ReadToEnd());
    var regex = new System.Text.RegularExpressions.Regex(values[0],
        System.Text.RegularExpressions.RegexOptions.IgnoreCase | System.Text.RegularExpressions.RegexOptions.CultureInvariant);
    foreach (string value in values.Skip(1))
    {
        var match = regex.Match(value);
        if (match.Success)
        {
            Console.Write(System.Text.Json.JsonSerializer.Serialize(match.Value));
            return 0;
        }
    }
    Console.Write("null");
    return 0;
}

if (args.Length == 2 && args[0] == "parse-photo-date")
{
    if (!DateTime.TryParse(args[1], out var stamp)) return 1;
    Console.WriteLine(stamp.ToString("yyyy:MM:dd HH:mm:ss", System.Globalization.CultureInfo.InvariantCulture));
    return 0;
}

if (args.Length == 1 && (args[0] == "log-image" || args[0] == "thumbnail"))
{
    try
    {
        using var input = Console.OpenStandardInput();
        using var preview = Image.Load(input);
        bool thumbnail = args[0] == "thumbnail";
        var size = new Size(640, 480);
        if (thumbnail)
        {
            double scale = Math.Max(preview.Width / 250.0, preview.Height / 250.0);
            size = new Size((int)Math.Round(preview.Width / scale),
                            (int)Math.Round(preview.Height / scale));
        }
        if (!thumbnail || preview.Size != size)
            preview.Mutate(context => context.Resize(new ResizeOptions
            {
                Mode = ResizeMode.Max,
                Size = size
            }));
        using var output = Console.OpenStandardOutput();
        if (thumbnail) preview.SaveAsWebp(output, new WebpEncoder { Quality = 70 });
        else preview.SaveAsJpeg(output);
        return 0;
    }
    catch (Exception error) when (error is UnknownImageFormatException or InvalidImageContentException)
    {
        Console.Error.Write(error.Message);
        return 1;
    }
}

if (args.Length == 1 && args[0] == "is-image")
{
    try
    {
        using var input = Console.OpenStandardInput();
        var info = Image.Identify(input);
        return info.Width > 0 && info.Height > 0 ? 0 : 1;
    }
    catch (UnknownImageFormatException) { return 1; }
    catch (InvalidImageContentException) { return 1; }
}

if (args.Length == 2 && args[0] == "identify")
{
    var info = Image.Identify(args[1]);
    Console.WriteLine(info.Width);
    Console.WriteLine(info.Height);
    Console.WriteLine(info.Metadata.DecodedImageFormat.Name);
    var exif = info.Metadata.ExifProfile;
    if (exif != null && exif.TryGetValue(SixLabors.ImageSharp.Metadata.Profiles.Exif.ExifTag.DateTimeOriginal, out var tag))
    {
        var raw = tag.Value;
        if (DateTime.TryParse(raw, out var date) || DateTime.TryParseExact(raw,
            new[] { "yyyy:MM:dd HH:mm:ss", "yyyy-MM-dd HH:mm:ss" },
            System.Globalization.CultureInfo.InvariantCulture, System.Globalization.DateTimeStyles.None, out date))
            Console.WriteLine(date.ToString("yyyy-MM-ddTHH:mm:ss", System.Globalization.CultureInfo.InvariantCulture));
    }
    return 0;
}

if ((args.Length < 3 || args.Length > 5) || !int.TryParse(args[2], out int quality) || quality < 0 || quality > 100)
    return 2;
using Image image = Image.Load(args[0]);
if (args.Length == 5)
{
    switch (args[4])
    {
        case "vertical": image.Mutate(op => op.Flip(FlipMode.Vertical)); break;
        case "horizontal": image.Mutate(op => op.Flip(FlipMode.Horizontal)); break;
        case string rotation when int.TryParse(rotation, out int degrees):
            image.Mutate(op => op.Rotate((float)degrees));
            break;
        case string resize when resize.StartsWith("resize:", StringComparison.Ordinal):
            var parts = resize.Split(':');
            if (parts.Length != 3 || !int.TryParse(parts[1], out var width)
                || !int.TryParse(parts[2], out var height)) return 2;
            image.Mutate(op => op.Resize(width,height));
            break;
        default: return 2;
    }
}
var format = args.Length == 3 ? "jpg" : args[3];
if (format == "source") format = image.Metadata.DecodedImageFormat.Name.ToLowerInvariant();
if (format == "jpeg") format = "jpg";
switch (format)
{
    case "jpg": image.Save(args[1], new JpegEncoder { Quality = quality }); break;
    case "webp": image.Save(args[1], new WebpEncoder { Quality = quality }); break;
    case "png": image.Save(args[1], new PngEncoder()); break;
    default:
        var destination = image.Configuration.ImageFormatsManager.ImageFormats.FirstOrDefault(
            f => f.Name.Equals(format,StringComparison.OrdinalIgnoreCase));
        if (destination == null) return 2;
        image.Save(args[1],image.Configuration.ImageFormatsManager.GetEncoder(destination));
        break;
}
Console.WriteLine(format);
return 0;
