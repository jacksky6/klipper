# Bounded Type 2 TLV / NDEF decoding for the PN532 UART diagnostic plugin.
#
# Copyright (C) 2026 jacksky6 <43677241+jacksky6@users.noreply.github.com>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import json


class TagDataError(ValueError):
    """Readable card data that is unsupported, malformed, or not NDEF."""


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
            raise TagDataError("Unsupported Type 2 TLV 0x%02X" % kind)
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
