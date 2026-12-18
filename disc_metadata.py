"""MusicBrainz album identification for audio CD images."""
from base64 import b64encode
from dataclasses import dataclass
from hashlib import sha1
from itertools import takewhile
import json
import subprocess
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import UUID

COVER_LIMIT = 8 * 1024 * 1024

@dataclass(frozen=True)
class Album:
    release: str
    title: str
    artist: str
    year: str
    country: str
    disc_number: int
    tracks: tuple
    cover_available: bool = False


@dataclass(frozen=True)
class SearchHit:
    release: str
    title: str
    artist: str
    year: str
    country: str
    detail: str = ""


def identity(disc):
    tracks = list(takewhile(lambda track:track.audio,disc.tracks))
    if not tracks:
        return None
    lead_out = (disc.tracks[len(tracks)].start-11400 if len(tracks)<len(disc.tracks) else disc.lead_out)+150
    first,last = tracks[0].number,tracks[-1].number
    offsets = [track.start+150 for track in tracks]
    offsets_hex = ''.join(f'{offset:08X}' for offset in offsets+[0]*(99-len(offsets)))
    encoded = f'{first:02X}{last:02X}{lead_out & 0xffffffff:08X}{offsets_hex}'.encode('ascii')
    identifier = b64encode(sha1(encoded).digest()).decode('ascii').translate(str.maketrans('+/=','._-'))
    return identifier, ' '.join(map(str,(first,last,lead_out,*offsets)))


def credit(record):
    artists = record.get('artist-credit') or []
    return ''.join((entry.get('name') or (entry.get('artist') or {}).get('name') or '')+
                   (entry.get('joinphrase') or '') for entry in artists)


def albums(payload, identifier, expected_count, *, allow_other_medium=False):
    matches = []
    for release in payload.get('releases') or []:
        media = release.get('media') or []
        medium = next((item for item in media if identifier is not None and
                       any(disc.get('id')==identifier for disc in item.get('discs') or [])),None)
        if medium is None:
            medium = next((item for item in media if item.get('track-count')==expected_count),None)
        if medium is None and allow_other_medium:
            medium = next((item for item in media if item.get('tracks')),None)
        if medium is None:
            continue
        result = []
        artist = credit(release)
        for track in medium.get('tracks') or []:
            recording = track.get('recording') or {}
            title = track.get('title') or recording.get('title') or ''
            position = track.get('position')
            if type(position) is int and 1<=position<=expected_count and title:
                result.append((position,title,credit(track) or credit(recording) or artist))
        if release.get('id') and release.get('title') and result:
            front = bool((release.get('cover-art-archive') or {}).get('front'))
            matches.append(Album(release['id'],release['title'],artist,(release.get('date') or '')[:4],
                                 release.get('country') or '',medium.get('position') or 1,tuple(result),front))
    return tuple(matches)


def query_field(name, value):
    specials = '+-&|!(){}[]^"~*?:\\/'
    term = ''.join(('\\' if ch in specials else '')+ch for ch in value.strip())
    return f"{name}:({term})" if term else ""


def cover_extension(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    raise ValueError("Choose a JPEG or PNG cover image.")


def read_cover(stream):
    data = stream.read(COVER_LIMIT+1)
    if len(data)>COVER_LIMIT:
        raise ValueError("The cover image exceeds 8 MiB.")
    cover_extension(data)
    return data


def thumbnail(data):
    result = subprocess.run(["ffmpeg","-nostdin","-v","error","-max_pixels","16000000",
                             "-i","pipe:0","-frames:v","1","-vf","scale=96:96:force_original_aspect_ratio=decrease",
                             "-f","gif","pipe:1"],input=data,capture_output=True,timeout=15)
    if result.returncode or not result.stdout.startswith((b"GIF87a",b"GIF89a")):
        raise ValueError("Could not read the cover image.")
    return result.stdout


class MusicBrainz:
    def __init__(self, base='https://musicbrainz.org/ws/2', user_agent='Hellfiles/0.2 (desktop disc metadata)',
                 covers='https://coverartarchive.org'):
        self.base = base.rstrip('/')
        self.user_agent = user_agent
        self.covers = covers.rstrip('/')
        self.lock = threading.Lock()
        self.last_request = None

    def get(self, path, query):
        request = Request(self.base+path+'?'+urlencode(query),
                          headers={'User-Agent':self.user_agent,'Accept':'application/json'})
        with self.lock:
            if self.last_request is not None:
                time.sleep(max(0, self.last_request+1-time.monotonic()))
            self.last_request = time.monotonic()
            with urlopen(request,timeout=10) as response:
                data = response.read(4*1024*1024+1)
        if len(data)>4*1024*1024:
            raise ValueError('The MusicBrainz response was too large.')
        document = json.loads(data)
        if not isinstance(document,dict):
            raise ValueError("MusicBrainz returned an unexpected response.")
        return document

    def lookup(self, disc):
        signature = identity(disc)
        if signature is None:
            return ()
        identifier,toc = signature
        try:
            found = self.get('/discid/'+identifier,{'toc':toc,'fmt':'json','cdstubs':'no',
                                                    'inc':'recordings+artist-credits+discids'})
        except HTTPError as exc:
            if exc.code != 404:
                raise
            exc.close()
            return ()
        expected_count = len(list(takewhile(lambda track:track.audio,disc.tracks)))
        return albums(found,identifier,expected_count)

    def search(self, album, artist):
        query = ' AND '.join(filter(None,(query_field('release',album),query_field('artist',artist))))
        if not query:
            raise ValueError("Enter an album title or artist.")
        payload = self.get('/release/',{'query':query,'limit':40,'fmt':'json'})
        results = []
        for release in payload.get('releases') or []:
            if not release.get('id') or not release.get('title'):
                continue
            label = next(iter(release.get('label-info') or []),{})
            description = release.get('disambiguation') or label.get('catalog-number') or ''
            results.append(SearchHit(release['id'],release['title'],credit(release),
                                     (release.get('date') or '')[:4],release.get('country') or '',description))
        return tuple(results)

    def release(self, disc, key):
        identifier = identity(disc)
        count = sum(track.audio for track in disc.tracks)
        release = self.get('/release/'+str(UUID(key)),{'inc':'artist-credits+recordings+labels+discids','fmt':'json'})
        matching = albums({'releases':[release]},identifier[0] if identifier else None,count,allow_other_medium=True)
        if not matching:
            raise ValueError("This release has no matching track information.")
        return matching[0]

    def cover(self, key):
        request = Request(f"{self.covers}/release/{UUID(key)}/front-500",
                          headers={"User-Agent":self.user_agent,"Accept":"image/jpeg, image/png"})
        try:
            with urlopen(request,timeout=10) as response:
                return read_cover(response)
        except HTTPError as exc:
            if exc.code!=404:
                raise
            exc.close()
            return None
