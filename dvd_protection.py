"""Recognize scrambled DVD payloads before writing a new file."""

from disc_dvd import SECTOR_BYTES


PACK_START = b'\0\0\1\xba'
PES_START = b'\0\0\1'


def sector_is_scrambled(sector):
    if len(sector) < 14 or not sector.startswith(PACK_START) or sector[4] & 0xc0 != 0x40:
        return False
    offset = 14 + (sector[13] & 7)
    while offset + 9 <= len(sector) and sector[offset:offset+3] == PES_START:
        packet_id = sector[offset+3]
        length = int.from_bytes(sector[offset+4:offset+6], 'big')
        flags = sector[offset+6]
        if (packet_id == 0xbd or 0xc0 <= packet_id <= 0xef) and flags & 0xc0 == 0x80 and flags & 0x30:
            return True
        if not length:
            break
        offset += 6 + length
    return False


def require_clear_vob(data):
    for start in range(0, len(data) - SECTOR_BYTES + 1, SECTOR_BYTES):
        if sector_is_scrambled(data[start:start+SECTOR_BYTES]):
            raise ValueError("This DVD is copy protected.")


def vob_ranges(volume):
    return sorted((start, start + size) for name, member in volume.files.items()
                  if name.endswith('.VOB') for start, size in member.extents if start % SECTOR_BYTES == 0)


def require_clear_image_chunk(data, offset, ranges):
    for start, end in ranges:
        if start >= offset + len(data):
            break
        if end > offset:
            require_clear_vob(data[max(0, start-offset):end-offset])
