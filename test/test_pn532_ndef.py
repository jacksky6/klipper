"""Bounded NDEF parsing, independent of Klipper and the UART transport."""
from pathlib import Path
import json
import sys
import unittest

REPO = Path(__file__).resolve().parents[1]
if not (REPO / "klippy").is_dir():
    REPO = REPO / "修改专用版klipper" / "klipper"
sys.path.insert(0, str(REPO))
from klippy.extras import pn532_ndef as ndef


def record(payload, kind=b"T", tnf=1, flags=0xc0, ident=None):
    short = len(payload) < 256
    header = flags | tnf | (0x10 if short else 0) | (8 if ident else 0)
    length = bytes([len(payload)]) if short else len(payload).to_bytes(4, "big")
    return (bytes([header, len(kind)]) + length
            + (bytes([len(ident)]) if ident else b"") + kind + (ident or b"")
            + payload)


class NdefTests(unittest.TestCase):
    def test_tlv_skips_null_control_and_proprietary_values(self):
        data = bytes.fromhex("00 01 03 a0 10 44 fd 02 fe 03 03 05")
        self.assertEqual(ndef.locate_ndef(data, 144), (12, 5))

    def test_partial_headers_and_extended_length(self):
        for data in (b"\x03", b"\x03\xff", b"\x03\xff\x01"):
            self.assertIsNone(ndef.locate_ndef(data, 496))
        self.assertEqual(ndef.locate_ndef(b"\x03\xff\x01\x20", 496), (4, 288))
        self.assertEqual(ndef.locate_ndef(b"\x03\x00", 144), (2, 0))

    def test_bad_tlv_and_capacity_fail_explicitly(self):
        for data in (b"\xfe", bytes(16), b"\x03\xff\x04\x00",
                     b"\xfd\x20", b"{garbage"):
            with self.subTest(data=data), self.assertRaises(ndef.TagDataError):
                ndef.locate_ndef(data, 16)

    def test_text_json_language_and_nested_spool(self):
        payload = b'\x02en{"meta":{"spool_id":"123"},"material":"PLA"}'
        result = ndef.decode_ndef(record(payload))[0]
        self.assertEqual(result["language"], "en")
        self.assertEqual(result["json"]["material"], "PLA")
        self.assertEqual(result["spool_id"], "123")

    def test_utf16_with_and_without_bom(self):
        for encoding in ("utf-16", "utf-16-be"):
            payload = b"\x82zh" + '{"material":"测试","spool_id":123}'.encode(encoding)
            result = ndef.decode_ndef(record(payload))[0]
            self.assertEqual(result["json"]["material"], "测试")
            self.assertEqual(result["spool_id"], "123")

    def test_long_mime_json_and_record_identifier(self):
        payload = ('{"note":"' + "x" * 280 + '","spool_id":123}').encode()
        result = ndef.decode_ndef(record(payload, b"application/json", 2,
                                         ident=b"filament"))[0]
        self.assertEqual(result["id"], b"filament".hex())
        self.assertEqual(result["spool_id"], "123")

    def test_binary_fe_is_payload_not_a_terminator(self):
        payload = b"\x00\xfe\xff\x03"
        result = ndef.decode_ndef(record(payload, b"application/octet-stream", 2))[0]
        self.assertEqual(result["payload_hex"], payload.hex())
        self.assertNotIn("text", result)

    def test_multiple_records_and_plain_text(self):
        message = (record(b"\x02enhello", flags=0x80)
                   + record(b'{"spool_id":123}', b"text/plain", 2, flags=0x40))
        results = ndef.decode_ndef(message)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["text"], "hello")
        self.assertNotIn("json", results[0])
        self.assertEqual(results[1]["spool_id"], "123")
        self.assertEqual(ndef.decode_ndef(b""), [])

    def test_truncation_and_invalid_record_flags_are_not_silently_accepted(self):
        valid = record(b'\x02en{"spool_id":123}')
        invalid = [valid[:n] for n in range(1, len(valid))]
        invalid += [bytes([valid[0] & ~0x80]) + valid[1:],
                    bytes([valid[0] & ~0x40]) + valid[1:],
                    bytes([valid[0] | 0x20]) + valid[1:], valid + valid]
        for message in invalid:
            with self.subTest(message=message), self.assertRaises(ndef.TagDataError):
                ndef.decode_ndef(message)

    def test_invalid_text_and_binary_json_lookalike(self):
        for payload in (b"", b"\x05en", b"\x02en\xff", b"\x42enhello"):
            with self.subTest(payload=payload), self.assertRaises(ndef.TagDataError):
                ndef.decode_ndef(record(payload))
        result = ndef.decode_ndef(record(b'\xff{"spool_id":123}',
                                         b"application/octet-stream", 2))[0]
        self.assertNotIn("spool_id", result)

    def test_spool_ids_must_be_positive_integers(self):
        for value in (True, False, 0, -1, 1.5, "PLA", "123\nM112"):
            result = ndef.decode_ndef(record(
                ('{"spool_id":%s}' % json.dumps(value)).encode(),
                b"application/json", 2))[0]
            self.assertNotIn("spool_id", result)


if __name__ == "__main__":
    unittest.main()
