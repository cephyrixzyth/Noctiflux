using System;
using System.Linq;
using System.IO;
using ImageMagick;

// Pictures come from strangers, so the format is decided here from the first bytes. ImageMagick is never
// left to guess one: it also reads scripts, documents and addresses.
static MagickFormat Format(byte[] data)
{
    bool Starts(string text, int at = 0) =>
        data.Length >= at + text.Length && data.AsSpan(at, text.Length).SequenceEqual(System.Text.Encoding.Latin1.GetBytes(text));
    if (Starts("\u00FF\u00D8\u00FF")) return MagickFormat.Jpeg;
    if (Starts("\u0089PNG\r\n\u001A\n")) return MagickFormat.Png;
    if (Starts("GIF87a") || Starts("GIF89a")) return MagickFormat.Gif;
    if (Starts("RIFF") && Starts("WEBP", 8)) return MagickFormat.WebP;
    if (Starts("II*\0") || Starts("MM\0*")) return MagickFormat.Tiff;
    if (Starts("qoif")) return MagickFormat.Qoi;
    if (Starts("BM") && data.Length >= 26) return MagickFormat.Bmp;
    if (data.Length > 6 && Starts("\0\0\u0001\0") && data[4] > 0) return MagickFormat.Ico;
    if (Starts("ftyp", 4))
    {
        foreach (var brand in new[] { "heic", "heix", "hevc", "hevx", "mif1" })
            if (Starts(brand, 8)) return MagickFormat.Heic;
        if (Starts("avif", 8)) return MagickFormat.Avif;
    }
    if (data.Length > 3 && data[0] == 'P' && data[1] >= '1' && data[1] <= '6' && data[2] <= ' ')
        return ((data[1] - '1') % 3) switch { 0 => MagickFormat.Pbm, 1 => MagickFormat.Pgm, _ => MagickFormat.Ppm };
    // TGA has no signature, only a header whose fields have to make sense together.
    if (data.Length > 18 && data[1] <= 1 && data[2] is 1 or 2 or 3 or 9 or 10 or 11 && data[16] is 8 or 15 or 16 or 24 or 32
        && data[12] + data[13] > 0 && data[14] + data[15] > 0) return MagickFormat.Tga;
    throw new InvalidDataException("This is not a picture in a supported format");
}

static byte[] Everything(Stream stream)
{
    using var copy = new MemoryStream();
    stream.CopyTo(copy);
    return copy.ToArray();
}

static MagickReadSettings Reading(byte[] data) => new() { Format = Format(data) };

// The names the server compares against: the usual format name, or the codec inside HEIC and AVIF.
static string Name(MagickFormat format) => format switch
{
    MagickFormat.Heic => "hevc",
    MagickFormat.Avif => "av1",
    MagickFormat.Pgm or MagickFormat.Ppm => "pbm",
    _ => format.ToString().ToLowerInvariant()
};

if (args.Length == 2 && args[0] == "info" || args.Length == 8 && args[0] == "convert") return DesktopPictures.Run(args);

if (args.Length == 2 && args[0] == "darkness")
{
    var data = File.ReadAllBytes(args[1]);
    using var frame = new MagickImage(data, Reading(data));
    frame.Alpha(AlphaOption.Off);
    using var pixels = frame.GetPixels();
    var values = pixels.ToByteArray(PixelMapping.RGB);
    long brightness = 0;
    for (var i = 0; i < values.Length; i += 3) brightness += (values[i] + values[i + 1] + values[i + 2]) / 3;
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
        var data = Everything(input);
        using var preview = new MagickImage(data, Reading(data));
        bool thumbnail = args[0] == "thumbnail";
        var size = new MagickGeometry(640, 480);
        if (thumbnail)
        {
            double scale = Math.Max(preview.Width / 250.0, preview.Height / 250.0);
            size = new MagickGeometry(Math.Max(1, (uint)Math.Round(preview.Width / scale)),
                                      Math.Max(1, (uint)Math.Round(preview.Height / scale))) { IgnoreAspectRatio = true };
        }
        preview.Resize(size);
        if (thumbnail) preview.Quality = 70;
        else
        {
            preview.BackgroundColor = MagickColors.Black;
            preview.Alpha(AlphaOption.Remove);
            preview.Quality = 75;
        }
        using var output = Console.OpenStandardOutput();
        output.Write(preview.ToByteArray(thumbnail ? MagickFormat.WebP : MagickFormat.Jpeg));
        return 0;
    }
    catch (Exception error) when (error is InvalidDataException or MagickException)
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
        var data = Everything(input);
        using var picture = new MagickImage();
        picture.Ping(data, Reading(data));
        return picture.Width > 0 && picture.Height > 0 ? 0 : 1;
    }
    catch (Exception error) when (error is InvalidDataException or MagickException) { return 1; }
}

if (args.Length == 2 && args[0] == "identify")
{
    try
    {
        var data = File.ReadAllBytes(args[1]);
        using var picture = new MagickImage();
        picture.Ping(data, Reading(data));
        Console.WriteLine(picture.Width);
        Console.WriteLine(picture.Height);
        Console.WriteLine(Name(Format(data)));
        var raw = picture.GetExifProfile()?.GetValue(ExifTag.DateTimeOriginal)?.Value?.TrimEnd('\0');
        if (DateTime.TryParse(raw, out var date) || DateTime.TryParseExact(raw,
            new[] { "yyyy:MM:dd HH:mm:ss", "yyyy-MM-dd HH:mm:ss" },
            System.Globalization.CultureInfo.InvariantCulture, System.Globalization.DateTimeStyles.None, out date))
            Console.WriteLine(date.ToString("yyyy-MM-ddTHH:mm:ss", System.Globalization.CultureInfo.InvariantCulture));
        return 0;
    }
    catch (Exception error) when (error is InvalidDataException or MagickException)
    {
        Console.Error.Write(error.Message);
        return 1;
    }
}

if ((args.Length < 3 || args.Length > 5) || !int.TryParse(args[2], out int quality) || quality < 0 || quality > 100)
    return 2;
try
{
    var data = File.ReadAllBytes(args[0]);
    var name = args.Length == 3 ? "jpg" : args[3];
    if (name == "source") name = Name(Format(data));
    if (name == "jpeg") name = "jpg";
    MagickFormat? target = name switch
    {
        "jpg" => MagickFormat.Jpeg, "png" => MagickFormat.Png, "webp" => MagickFormat.WebP, "gif" => MagickFormat.Gif,
        "bmp" => MagickFormat.Bmp, "tiff" => MagickFormat.Tiff, "tga" => MagickFormat.Tga, "pbm" => MagickFormat.Ppm,
        "qoi" => MagickFormat.Qoi, _ => null
    };
    if (target == null)
    {
        Console.Error.Write("Pictures cannot be saved as " + name);
        return 2;
    }
    using var frames = new MagickImageCollection(data, Reading(data));
    // Only these formats hold several frames; anything else keeps the first.
    if (target is MagickFormat.Gif or MagickFormat.WebP or MagickFormat.Tiff)
    {
        if (frames.Count > 1 && target != MagickFormat.Tiff) frames.Coalesce();
    }
    else while (frames.Count > 1) frames.RemoveAt(frames.Count - 1);
    foreach (var image in frames)
    {
        image.BackgroundColor = target is MagickFormat.Jpeg or MagickFormat.Ppm ? MagickColors.Black : MagickColors.Transparent;
        if (args.Length == 5)
        {
            switch (args[4])
            {
                case "vertical": image.Flip(); break;
                case "horizontal": image.Flop(); break;
                case string rotation when int.TryParse(rotation, out int degrees):
                    image.Rotate(degrees);
                    image.ResetPage();
                    break;
                case string resize when resize.StartsWith("resize:", StringComparison.Ordinal):
                    var parts = resize.Split(':');
                    if (parts.Length != 4 || !int.TryParse(parts[3], out var mode) || !uint.TryParse(parts[1], out var width) || !uint.TryParse(parts[2], out var height)
                        || width + height == 0) return 2;
                    // A missing side follows from the shape of the picture.
                    if (width == 0) width = Math.Max(1, (uint)Math.Round((double)image.Width * height / image.Height));
                    if (height == 0) height = Math.Max(1, (uint)Math.Round((double)image.Height * width / image.Width));
                    // The modes of the Resize Image element: 2 contain, 3 cover, 4 pad, 5 shrink only, 6 fill at least, others stretch.
                    image.Resize(new MagickGeometry(width, height)
                    {
                        IgnoreAspectRatio = mode is < 2 or > 6, FillArea = mode is 3 or 6, Greater = mode == 5
                    });
                    if (mode is 3 or 4) image.Extent(width, height, Gravity.Center, mode == 4 ? MagickColors.Black : image.BackgroundColor);
                    image.ResetPage();
                    break;
                default: return 2;
            }
        }
        if (target is MagickFormat.Jpeg or MagickFormat.Ppm) image.Alpha(AlphaOption.Remove);
        if (target is MagickFormat.Jpeg or MagickFormat.WebP) image.Quality = (uint)Math.Max(1, quality);
    }
    File.WriteAllBytes(args[1], frames.ToByteArray(target.Value));
    Console.WriteLine(name);
    return 0;
}
catch (Exception error) when (error is InvalidDataException or MagickException)
{
    Console.Error.Write(error.Message);
    return 1;
}
