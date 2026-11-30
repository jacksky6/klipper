# Type 2 NDEF / raw content decoding for the PN532 UART diagnostic plugin.
#
# Copyright (C) 2026 jacksky6 <43677241+jacksky6@users.noreply.github.com>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import json
import re


class TagDataError(ValueError):
    """Readable card data that is unsupported, malformed, or not NDEF."""


class NonNdefLayout(TagDataError):
    """An unrecognized TLV type requires inspecting the raw user area."""


def locate_ndef(data, capacity):
    """Return (offset, length), or None while a TLV header is incomplete.

    Walk TLVs by their declared length. In particular, FE inside a value
    is data, not a Terminator TLV. Never extend beyond the CC data area.
    """
    offset = 0
    while offset < len(data):
        kind = data[offset]
        offset += 1
        if kind == 0:
            continue
        if kind == 0xfe:
            raise TagDataError("No NDEF message TLV on this tag")
        if kind not in (1, 2, 3, 0xfd):
            raise NonNdefLayout("Unsupported Type 2 TLV 0x%02X" % kind)
        if offset >= len(data):
            break
        length = data[offset]
        offset += 1
        if length == 0xff:
            if offset + 2 > len(data):
                break
            length = int.from_bytes(data[offset:offset + 2], "big")
            offset += 2
        if offset + length > capacity:
            raise TagDataError("TLV length exceeds the CC data capacity")
        if kind == 3:
            return offset, length
        offset += length
    if len(data) >= capacity:
        raise TagDataError("No complete NDEF message TLV on this tag")
    return None


def _spool_id(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key.lower() in ("spool_id", "spool", "filament"):
                if type(item) is int and item > 0:
                    return str(item)
                if isinstance(item, str):
                    text = item.strip()
                    if text.isascii() and text.isdigit() and int(text) > 0:
                        return str(int(text))
        children = value.values()
    elif isinstance(value, list):
        children = value
    else:
        return None
    for item in children:
        result = _spool_id(item)
        if result is not None:
            return result
    return None


def _json_object_end(data, start):
    """Find a balanced object's end, respecting strings and escapes."""
    stack = [ord('}')]
    quoted = escaped = False
    for offset in range(start + 1, len(data)):
        byte = data[offset]
        if quoted:
            if escaped:
                escaped = False
            elif byte == ord('\\'):
                escaped = True
            elif byte == ord('"'):
                quoted = False
        elif byte == ord('"'):
            quoted = True
        elif byte in (ord('{'), ord('[')):
            stack.append(ord('}') if byte == ord('{') else ord(']'))
        elif byte in (ord('}'), ord(']')):
            if byte != stack.pop():
                return None
            if not stack:
                return offset + 1
    return None


def _reject_json_constant(value):
    raise ValueError("Non-JSON constant " + value)


def decode_raw_content(data):
    """Inspect a fully read non-NDEF area, without repairing missing data.

    A single complete UTF-8 JSON object may follow a binary header. If only
    fragments remain, preserve text and label any spool ID as unverified.
    Never accept a nested object salvaged from an incomplete outer object.
    """
    objects = []
    offset = 0
    while True:
        start = data.find(b'{', offset)
        if start < 0:
            break
        end = _json_object_end(data, start)
        if end is None:
            break
        payload = data[start:end]
        try:
            text = payload.decode('utf-8')
            value = json.loads(text, parse_constant=_reject_json_constant)
        except (UnicodeError, ValueError):
            pass
        else:
            record = {'tnf': None, 'type': 'application/json', 'id': '',
                      'payload_hex': payload.hex(), 'text': text, 'json': value}
            spool = _spool_id(value)
            if spool is not None:
                record['spool_id'] = spool
            objects.append((start, record))
        offset = end
    if len(objects) == 1:
        start, record = objects[0]
        return {'format': 'raw_json', 'json_offset': start,
                'records': [record], 'candidate_spool_ids': []}
    # These are diagnostic candidates only, never verified spool_ids or
    # commands. Require a closed quoted field and a positive whole number.
    candidates = []
    pattern = (rb'"(?:spool_id|spool|filament)"\s*:\s*'
               rb'(?:"([0-9]+)"|([0-9]+))(?=\s*[,}\x00\xfe]|$)')
    for match in re.finditer(pattern, data, re.IGNORECASE):
        value = int(match.group(1) or match.group(2))
        if value > 0 and str(value) not in candidates:
            candidates.append(str(value))
    warning = ('Multiple complete JSON objects; no object selected' if objects
               else 'No complete JSON object; raw data retained')
    return {'format': 'raw', 'records': [], 'parse_warning': warning,
            'candidate_spool_ids': candidates,
            'raw_text': data.decode('utf-8', 'backslashreplace')}


def _decode_record(tnf, kind, ident, payload):
    result = {"tnf": tnf, "type": kind.decode("ascii", "backslashreplace"),
              "id": ident.hex(), "payload_hex": payload.hex()}
    try:
        if tnf == 1 and kind == b"T":
            if not payload or payload[0] & 0x40:
                raise TagDataError("Invalid NDEF Text status byte")
            lang_end = 1 + (payload[0] & 0x3f)
            if lang_end > len(payload):
                raise TagDataError("Truncated NDEF Text language")
            result["language"] = payload[1:lang_end].decode("ascii")
            text = payload[lang_end:]
            encoding = "utf-8"
            if payload[0] & 0x80:
                encoding = ("utf-16" if text.startswith((b"\xff\xfe", b"\xfe\xff"))
                            else "utf-16-be")
            result["text"] = text.decode(encoding)
        elif tnf == 2 and kind.lower().split(b";", 1)[0].strip() in (
                b"application/json", b"text/plain"):
            result["text"] = payload.decode("utf-8")
    except UnicodeError as error:
        raise TagDataError("Invalid NDEF text encoding: %s" % error) from error
    if "text" in result:
        try:
            result["json"] = json.loads(result["text"])
        except ValueError:
            pass
        else:
            spool = _spool_id(result["json"])
            if spool is not None:
                result["spool_id"] = spool
    return result


def decode_ndef(message):
    """Decode complete, unchunked NDEF records without discarding bad bytes.

    Text (UTF-8/UTF-16), text/plain and application/json are interpreted.
    Other payloads remain hexadecimal; binary data is never scraped for IDs.
    """
    records = []
    offset = 0
    while offset < len(message):
        if offset + 2 > len(message):
            raise TagDataError("Truncated NDEF record header")
        header, type_len = message[offset:offset + 2]
        offset += 2
        if bool(header & 0x80) != (not records):
            raise TagDataError("Invalid NDEF message-begin flag")
        if header & 0x20:
            raise TagDataError("Chunked NDEF records are not supported")
        tnf = header & 7
        if tnf in (6, 7):
            raise TagDataError("Unsupported NDEF type-name format")
        size = 1 if header & 0x10 else 4
        if offset + size > len(message):
            raise TagDataError("Truncated NDEF payload length")
        payload_len = int.from_bytes(message[offset:offset + size], "big")
        offset += size
        id_len = 0
        if header & 8:
            if offset >= len(message):
                raise TagDataError("Truncated NDEF identifier length")
            id_len = message[offset]
            offset += 1
        if ((tnf == 0 and (type_len or payload_len or id_len))
                or (tnf == 5 and type_len)):
            raise TagDataError("Invalid NDEF empty/unknown record")
        end = offset + type_len + id_len + payload_len
        if end > len(message):
            raise TagDataError("Truncated NDEF record data")
        kind = message[offset:offset + type_len]
        offset += type_len
        ident = message[offset:offset + id_len]
        offset += id_len
        records.append(_decode_record(tnf, kind, ident, message[offset:end]))
        offset = end
        if header & 0x40:
            if offset != len(message):
                raise TagDataError("Unexpected data after NDEF message end")
            return records
    if records:
        raise TagDataError("Missing NDEF message-end flag")
    return records
