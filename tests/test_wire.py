"""Tests for wire.py (stage W3, Python half): the canonical row, its checksum
and its JSON, against the golden vectors made by the TR4W tree's independent
oracle (tests/data/golden_vectors.json, from make_vectors.py).

Run from the repository root, isolated from the current directory:

   python -I -m unittest discover -s tests -v
"""

import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import serverstore  # noqa: E402
import wire  # noqa: E402

DATA_DIR = os.path.join(HERE, 'data')


def load_json(path):
   with open(path, 'r', encoding='utf-8') as f:
      return json.load(f)


COLUMNS = load_json(os.path.join(DATA_DIR, 'columns.json'))
VECTORS = load_json(os.path.join(DATA_DIR, 'golden_vectors.json'))
CODEC = wire.WireCodec(COLUMNS)
NAMES = CODEC.names


def row(**overrides):
   values = CODEC.default_values()
   for name, value in overrides.items():
      values[NAMES.index(name)] = value
   return values


class TestGoldenVectors(unittest.TestCase):
   """Both ways, for every vector: Python produces what the oracle wrote, and
   reads what the oracle wrote back to the oracle's values."""

   def test_there_are_vectors(self):
      self.assertEqual(len(VECTORS['rows']), 14)
      self.assertEqual(len(COLUMNS), 93)

   def test_canonical_stream_and_crc(self):
      for v in VECTORS['rows']:
         with self.subTest(v['label']):
            self.assertEqual(CODEC.canonical(v['values']).hex(), v['canonical_hex'])
            self.assertEqual(wire.crc_text(CODEC.crc(v['values'])), v['crc'])

   def test_encode_is_byte_identical_to_the_oracle(self):
      for v in VECTORS['rows']:
         with self.subTest(v['label']):
            self.assertEqual(CODEC.encode(v['values']), v['json_omit'])

   def test_encode_strips_a_nul_from_the_raw_input(self):
      # A vector with an "input" held a NUL; "values" is it stripped.
      seen = 0
      for v in VECTORS['rows']:
         if 'input' in v:
            seen += 1
            with self.subTest(v['label']):
               self.assertEqual(CODEC.encode(v['input']), v['json_omit'])
      self.assertGreater(seen, 0)

   def test_decode_reads_the_oracle_json_to_its_values(self):
      for v in VECTORS['rows']:
         with self.subTest(v['label']):
            values, stated = CODEC.decode(v['json_omit'])
            self.assertEqual(values, v['values'])
            self.assertEqual(wire.crc_text(stated), v['crc'])
            self.assertEqual(CODEC.decode_verified(v['json_omit']), v['values'])

   def test_round_trip_naming_every_field(self):
      for v in VECTORS['rows']:
         with self.subTest(v['label']):
            full = CODEC.encode(v['values'], omit=False)
            self.assertEqual(CODEC.decode_verified(full), v['values'])
            # Every column is named, plus "k".
            self.assertEqual(len(json.loads(full)), len(COLUMNS) + 1)

   def test_omitted_json_is_shorter_than_full(self):
      v = VECTORS['rows'][1]
      self.assertLess(len(CODEC.encode(v['values'])),
                      len(CODEC.encode(v['values'], omit=False)))


class TestItuRegion(unittest.TestCase):
   """Protocol 8: rcvd_itu_region is column 92 (index 91); protocol 9 puts
   rcvd_is_club_member after it, as the last column (tag 93, index 92)."""

   def test_it_is_the_second_last_column_and_numeric(self):
      self.assertEqual(NAMES[-2], 'rcvd_itu_region')
      self.assertEqual(NAMES.index('rcvd_itu_region'), 91)
      self.assertTrue(COLUMNS[-2]['num'])
      self.assertEqual(COLUMNS[-2]['def'], '')

   def test_the_club_member_flag_is_the_last_column_and_numeric(self):
      self.assertEqual(NAMES[-1], 'rcvd_is_club_member')
      self.assertEqual(NAMES.index('rcvd_is_club_member'), 92)
      self.assertTrue(COLUMNS[-1]['num'])
      self.assertEqual(COLUMNS[-1]['def'], '')

   def test_a_club_member_row_round_trips_through_the_codec(self):
      values = row(guid='pcc-1', callsign='W1AW', rcvd_is_club_member='1')
      text = CODEC.encode(values)
      self.assertIn('"rcvd_is_club_member":1', text.replace(' ', ''))
      self.assertEqual(CODEC.decode_verified(text), values)

   def test_a_region_3_row_round_trips_through_the_codec(self):
      values = row(guid='mm-1', callsign='W1AW/MM', rcvd_itu_region='3')
      text = CODEC.encode(values)
      self.assertIn('"rcvd_itu_region":3', text.replace(' ', ''))
      self.assertEqual(CODEC.decode_verified(text), values)

   def test_a_row_with_no_region_omits_it(self):
      text = CODEC.encode(row(guid='x', callsign='W1AW'))
      self.assertNotIn('rcvd_itu_region', text)


class TestEncode(unittest.TestCase):
   def test_null_and_zero_stay_distinct(self):
      # mult_domestic DEFAULT 0: NULL is sent as null, 0 is omitted.
      null_row = row(callsign='K1ABC', mult_domestic='')
      self.assertIn('"mult_domestic":null', CODEC.encode(null_row))
      zero_row = row(callsign='K1ABC', mult_domestic='0')
      self.assertNotIn('mult_domestic', CODEC.encode(zero_row))
      # rst_sent has no default: a real 0 is sent as 0.
      self.assertIn('"rst_sent":0',
                    CODEC.encode(row(callsign='K1ABC', rst_sent='0')))

   def test_text_zero_stays_a_string(self):
      text = CODEC.encode(row(callsign='K1ABC', exchange_received='0'))
      self.assertIn('"exchange_received":"0"', text)

   def test_wrong_width_is_refused(self):
      with self.assertRaises(wire.WireError):
         CODEC.encode(['x'])

   def test_non_canonical_number_is_refused(self):
      for bad in ('14.025', '0x1F', '$1F', ' 7', '+7', '1e3', '-'):
         with self.subTest(bad):
            with self.assertRaises(wire.WireError):
               CODEC.encode(row(callsign='K1ABC', freq_tx_hz=bad))

   def test_a_value_over_65535_bytes_is_refused(self):
      with self.assertRaises(wire.WireError):
         CODEC.encode(row(callsign='K1ABC', notes='x' * 65536))

   def test_the_member_k_is_not_a_column_name(self):
      with self.assertRaises(wire.WireError):
         wire.WireCodec([{'name': 'k', 'num': False, 'def': ''}])

   def test_duplicate_or_empty_names_are_refused(self):
      with self.assertRaises(wire.WireError):
         wire.WireCodec([{'name': 'a', 'num': False, 'def': ''},
                         {'name': 'a', 'num': False, 'def': ''}])
      with self.assertRaises(wire.WireError):
         wire.WireCodec([{'name': '', 'num': False, 'def': ''}])


class TestDecode(unittest.TestCase):
   def good(self, **overrides):
      return CODEC.encode(row(callsign='K1ABC', **overrides))

   def mutate(self, text, fn):
      obj = json.loads(text)
      fn(obj)
      return json.dumps(obj, ensure_ascii=False, separators=(',', ':'))

   def test_not_json(self):
      for bad in ('', 'nope', '{', '[1,2]', '"x"', '12', 'null'):
         with self.subTest(bad):
            with self.assertRaises(wire.WireError):
               CODEC.decode(bad)

   def test_deeply_nested_json_is_an_error_not_a_crash(self):
      with self.assertRaises(wire.WireError):
         CODEC.decode('[' * 100000)

   def test_bad_checksum(self):
      text = self.mutate(self.good(), lambda o: o.update(callsign='K1XYZ'))
      with self.assertRaisesRegex(wire.WireError, 'bad checksum'):
         CODEC.decode_verified(text)

   def test_missing_or_malformed_checksum(self):
      for fn in (lambda o: o.pop('k'),
                 lambda o: o.update(k='12345'),
                 lambda o: o.update(k='ZZZZZZZZ'),
                 lambda o: o.update(k=12345678),
                 lambda o: o.update(k=None)):
         with self.subTest(fn):
            text = self.mutate(self.good(), fn)
            with self.assertRaisesRegex(wire.WireError, 'no well-formed checksum'):
               CODEC.decode_verified(text)

   def test_a_lower_case_checksum_is_accepted(self):
      text = self.mutate(self.good(), lambda o: o.update(k=o['k'].lower()))
      self.assertEqual(CODEC.decode_verified(text)[CODEC.names.index('callsign')],
                       'K1ABC')

   def test_bad_numbers(self):
      for member in (14.025, '14.025', '0x1F', True, [1], {'a': 1},
                     2 ** 63, -(2 ** 63) - 1, '99999999999999999999'):
         with self.subTest(repr(member)):
            text = self.mutate(self.good(), lambda o: o.update(freq_tx_hz=member))
            with self.assertRaises(wire.WireError):
               CODEC.decode(text)

   def test_a_numeric_string_of_canonical_digits_is_accepted(self):
      text = self.mutate(self.good(), lambda o: o.update(freq_tx_hz='14025000'))
      values, _ = CODEC.decode(text)
      self.assertEqual(values[CODEC.names.index('freq_tx_hz')], '14025000')

   def test_int64_limits_are_accepted(self):
      for n in (2 ** 63 - 1, -(2 ** 63)):
         text = self.mutate(self.good(), lambda o: o.update(freq_tx_hz=n))
         values, _ = CODEC.decode(text)
         self.assertEqual(values[CODEC.names.index('freq_tx_hz')], str(n))

   def test_a_text_column_cannot_be_a_list_or_bool(self):
      for member in ([1], {'a': 1}, True, 1.5):
         with self.subTest(repr(member)):
            text = self.mutate(self.good(), lambda o: o.update(rcvd_name=member))
            with self.assertRaises(wire.WireError):
               CODEC.decode(text)

   def test_unknown_members_are_ignored(self):
      text = self.mutate(self.good(), lambda o: o.update(some_future_column=5))
      values, stated = CODEC.decode(text)
      self.assertEqual(values, row(callsign='K1ABC'))
      self.assertEqual(stated, CODEC.crc(values))

   def test_absent_means_the_default_not_unchanged(self):
      values, _ = CODEC.decode('{"k":"00000000"}')
      self.assertEqual(values, CODEC.default_values())

   def test_a_nul_in_json_is_blank(self):
      text = '{"callsign":"K1\\u0000ABC","k":"00000000"}'
      values, _ = CODEC.decode(text)
      self.assertEqual(values[CODEC.names.index('callsign')], 'K1ABC')

   def test_a_lone_surrogate_is_refused(self):
      text = '{"callsign":"\\ud800","k":"00000000"}'
      with self.assertRaises(wire.WireError):
         CODEC.decode_verified(text)

   def test_non_ascii_survives(self):
      for name in ('José', 'Иван', '山田太郎', '73 \U0001F600'):
         with self.subTest(name):
            text = CODEC.encode(row(callsign='X1X', rcvd_name=name))
            values = CODEC.decode_verified(text)
            self.assertEqual(values[CODEC.names.index('rcvd_name')], name)

   def test_stored_values_fit_the_store(self):
      # What decode accepts is what serverstore will bind: same number rule.
      for text in ('0', '-1', '14025000', str(2 ** 63 - 1)):
         self.assertIsNotNone(serverstore.try_canonical_int64(text))


class TestColumnsCopy(unittest.TestCase):
   def test_the_servers_column_file_is_the_tests_copy(self):
      with open(os.path.join(ROOT, 'wire_columns.json'), 'rb') as a, \
           open(os.path.join(DATA_DIR, 'columns.json'), 'rb') as b:
         self.assertEqual(a.read(), b.read(),
                          'wire_columns.json differs from tests/data/columns.json')


if __name__ == '__main__':
   unittest.main()
