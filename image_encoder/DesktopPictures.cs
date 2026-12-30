using System;
using System.Buffers.Binary;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Text;
using System.Text.Json;
using ImageMagick;

// The pictures of the desktop formulas: "info PATH" and "convert SOURCE TARGET FORMAT MODE WIDTH HEIGHT QUALITY".
static class DesktopPictures
{
    static void WriteIcon(MagickImage input, string path)
    {
        uint side = Math.Max(input.Width, input.Height);
        using var square = new MagickImage(MagickColors.Transparent, side, side);
        square.Composite(input, (int)((side-input.Width)/2), (int)((side-input.Height)/2), CompositeOperator.Over);
        var chunks = new (string name, uint size)[] {
            ("ic07",128), ("ic08",256), ("ic09",512), ("ic10",1024), ("ic11",32),
            ("ic12",64), ("ic13",256), ("ic14",512), ("icp4",16), ("icp5",32)
        };
        var cache = new Dictionary<uint,byte[]>();
        using var stream = File.Create(path);
        var length = new byte[4];
        stream.Write("icns"u8);
        stream.Write(length);
        foreach (var (name, size) in chunks)
        {
            if (!cache.TryGetValue(size, out var pixels))
            {
                using var frame = (input.Width == input.Height ? input : square).Clone();
                frame.Resize(new MagickGeometry(size, size));
                pixels = frame.ToByteArray(MagickFormat.Png);
                cache[size] = pixels;
            }
            stream.Write(Encoding.ASCII.GetBytes(name));
            BinaryPrimitives.WriteInt32BigEndian(length, pixels.Length + 8);
            stream.Write(length);
            stream.Write(pixels);
        }
        BinaryPrimitives.WriteInt32BigEndian(length, checked((int)stream.Length));
        stream.Position = 4;
        stream.Write(length);
    }

    public static int Run(string[] args)
    {
        try
        {
            var path = args[1];
            var settings = new MagickReadSettings();
            if (Path.GetExtension(path).Equals(".svg", StringComparison.OrdinalIgnoreCase))
            {
                settings.BackgroundColor = MagickColors.Transparent;
                settings.Density = new Density(300);
            }
            using var image = new MagickImage(path, settings);
            if (args[0] == "info")
            {
                var exif = image.GetExifProfile();
                DateTime date = File.GetCreationTime(path);
                if (date == DateTime.MinValue) date = File.GetLastWriteTime(path);
                var stamp = exif?.GetValue(ExifTag.DateTimeOriginal)?.Value ?? exif?.GetValue(ExifTag.DateTimeDigitized)?.Value;
                bool taken = DateTime.TryParseExact(stamp, "yyyy:MM:dd HH:mm:ss", CultureInfo.InvariantCulture, DateTimeStyles.None, out var parsed);
                if (taken) date = parsed;
                Console.WriteLine(JsonSerializer.Serialize(new {
                    FileName = Path.GetFileNameWithoutExtension(path), Extension = Path.GetExtension(path).TrimStart('.'),
                    image.Width, image.Height, CameraMake = exif?.GetValue(ExifTag.Make)?.Value?.Trim(),
                    CameraModel = exif?.GetValue(ExifTag.Model)?.Value?.Trim(), date.Year, date.Month, date.Day,
                    DateTaken = taken ? date.ToString("s") : null
                }));
                return 0;
            }
            var mode = args[4];
            var width = uint.Parse(args[5]);
            var height = uint.Parse(args[6]);
            using var canvas = mode == "Pad" ? new MagickImage(MagickColors.Black, width, height) : null;
            if (mode != "Off")
            {
                var geometry = new MagickGeometry(width,height) { FillArea = mode == "Cover", IgnoreAspectRatio = mode == "Fill" };
                image.Resize(geometry);
                if (mode == "Cover") image.Crop(width, height, Gravity.Center);
                if (canvas != null) canvas.Composite(image, (int)((width-image.Width)/2), (int)((height-image.Height)/2), CompositeOperator.Over);
            }
            var output = canvas ?? image;
            output.Quality = uint.Parse(args[7]);
            if (args[3] == "ICNS") WriteIcon(output, args[2]);
            else
            {
                var format = Enum.Parse<MagickFormat>(args[3], true);
                if (format == MagickFormat.Ico)
                    output.Settings.SetDefine(MagickFormat.Icon, "auto-resize", "256,128,96,64,48,40,32,24,20,16");
                output.Write(args[2], format);
            }
            return 0;
        }
        catch (Exception error)
        {
            Console.Error.WriteLine(error.Message);
            return 1;
        }
    }
}
