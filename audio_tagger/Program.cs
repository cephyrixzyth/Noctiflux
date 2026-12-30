using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using TagLib;

if (args.Length == 2 && args[0] == "has-cover")
{
    using var source = TagLib.File.Create(args[1]);
    Console.WriteLine(source.Tag.Pictures.Any() ? "yes" : "no");
    return 0;
}
if (args.Length == 3 && args[0] == "embed-cover")
{
    using var source = TagLib.File.Create(args[1]);
    source.Tag.Pictures = Array.Empty<IPicture>();
    source.Tag.Pictures = new[]{new Picture(args[2]){Type=PictureType.FrontCover}};
    source.Save();
    return 0;
}

if (args.Length == 3 && args[0] == "extract-cover")
{
    using var source = TagLib.File.Create(args[1]);
    var pictures = source.Tag.Pictures;
    var picture = pictures.FirstOrDefault(p => p.Type == PictureType.FrontCover) ?? pictures.FirstOrDefault();
    var mime = picture?.MimeType?.ToLowerInvariant();
    var extension = mime?.Contains("jpeg") == true ? "jpg" : mime?.Contains("png") == true ? "png" : null;
    if (extension != null && picture.Data.Count > 0)
    {
        System.IO.File.WriteAllBytes(args[2],picture.Data.Data);
        Console.WriteLine(extension);
    }
    return 0;
}

if (args.Length == 2 && args[0] == "read")
{
    using var source = TagLib.File.Create(args[1]);
    var original = source.Tag;
    var artist = original.FirstPerformer ?? original.FirstAlbumArtist ?? "";
    var fields = new Dictionary<string,string>{
        ["Title"]=original.Title ?? "", ["Album"]=original.Album ?? "", ["Artist"]=artist,
        ["AlbumArtist"]=original.FirstAlbumArtist ?? artist, ["Genres"]=string.Join(";",original.Genres),
        ["Year"]=(original.Year>0 ? original.Year.ToString() : original.DateTagged?.Year.ToString()) ?? "",
        ["Track"]=original.Track.ToString(), ["Disc"]=original.Disc.ToString()
    };
    Console.WriteLine(JsonSerializer.Serialize(fields));
    return 0;
}

if (args.Length == 2 && args[0] == "replay-gain")
{
    var gains = JsonSerializer.Deserialize<Dictionary<string,double>>(Console.In.ReadToEnd());
    using var song = TagLib.File.Create(args[1]);
    var before = song.TagTypesOnDisk;
    var notes = song.Tag;
    foreach (var pair in gains)
        switch (pair.Key)
        {
            case "ReplayGainTrackGain": notes.ReplayGainTrackGain = pair.Value; break;
            case "ReplayGainTrackPeak": notes.ReplayGainTrackPeak = pair.Value; break;
            case "ReplayGainAlbumGain": notes.ReplayGainAlbumGain = pair.Value; break;
            case "ReplayGainAlbumPeak": notes.ReplayGainAlbumPeak = pair.Value; break;
        }
    // TagLib starts other kinds of tags as well, which have no room for these values.
    song.RemoveTags((TagTypes.Id3v1 | TagTypes.DivX | TagTypes.MovieId) & ~before);
    song.Save();
    return 0;
}

bool merge = args.Length == 2 && args[0] == "merge";
if (!merge && args.Length != 1) return 2;
var values = JsonSerializer.Deserialize<Dictionary<string,string>>(Console.In.ReadToEnd());
using var media = TagLib.File.Create(args[^1]);
var tag = media.Tag;
if (!merge) tag.Clear();
foreach (var pair in values)
{
    var value = pair.Value;
    switch (pair.Key)
    {
        case "Title": tag.Title = value; break;
        case "Artist": tag.Performers = new[]{Artist(value)}; break;
        case "AlbumArtist": tag.AlbumArtists = new[]{merge ? value : Artist(value)}; break;
        case "Album": tag.Album = value; break;
        case "Genres": tag.Genres = value.Split(';',StringSplitOptions.RemoveEmptyEntries); break;
        case "Year": tag.Year = uint.Parse(value); break;
        case "Track": tag.Track = uint.Parse(value); break;
        case "Disc": tag.Disc = uint.Parse(value); break;
        case "MusicBrainzArtistId": tag.MusicBrainzArtistId = value; break;
        case "MusicBrainzReleaseGroupId": tag.MusicBrainzReleaseGroupId = value; break;
        case "MusicBrainzReleaseId": tag.MusicBrainzReleaseId = value; break;
        case "MusicBrainzReleaseType": tag.MusicBrainzReleaseType = value; break;
        case "MusicBrainzTrackId": tag.MusicBrainzTrackId = value; break;
        case "CoverArt": tag.Pictures = new[]{new Picture(value){Type=PictureType.FrontCover}}; break;
    }
}
media.Save();
return 0;

static string Artist(string name) => name.ToLowerInvariant() switch
{
    "pink" => "P!nk",
    "p j harvey" => "PJ Harvey",
    _ => name
};
