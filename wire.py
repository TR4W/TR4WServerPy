"""The multi-op wire's canonical QSO row (TR4W issues 300 and 341, stage W3).

Standard library only, like the rest of this server.

THE RULES are section 13.1, 13.4 and 13.7 of docs/TR4WSERVER_SQLITE_DESIGN.md in
the TR4W repository.  The Pascal side is src/uWireQso.pas; the independent
oracle is tr4w/test/wire/make_vectors.py, whose output (golden_vectors.json) both
implementations must reproduce byte for byte.  tests/test_wire.py does that for
this one, in both directions.  Where this module and that section disagree, the
section wins.

A ROW is a list of strings, one per wire column, in column order (the order of
columns.json).  NULL and '' are one value, spelt ''.  An integer is its canonical
digits (an optional '-', then ASCII digits).  Text is the native string; the wire
carries it as UTF-8.

THE CANONICAL STREAM (canonical): for EVERY column in order, defaults included:
the tag (the 1-based column number, one byte), the value's UTF-8 byte length (two
bytes, little-endian), the bytes.  It is the same whether or not a sender omitted
anything.  The record checksum (crc) is CRC-32 (zlib's) over it.

THE JSON (encode / decode): a field EQUAL TO ITS COLUMN'S DEFAULT is left out --
never "is zero", so a nullable column's NULL and its 0 stay distinct.  A numeric
field is a JSON number, or null when NULL; a text field is a string.  Member "k"
is the checksum as 8 upper-case hex digits.  The receiver starts every field at
its default and overlays what arrived; an unknown member is ignored (a newer
sender's column).  A numeric value that is not canonical digits, or does not fit
64 bits, is refused (the same rule serverstore applies before a write).

A NUL character never goes on the wire: encode strips it, and so does decode
(a sender that sent one computed its checksum over the stripped value).
"""

import json
import re
import zlib

import serverstore

CRC_MEMBER = 'k'
MAX_COLUMNS = 255          # the tag is one byte
MAX_VALUE_BYTES = 0xFFFF   # the length is two bytes

_CRC_TEXT = re.compile(r'[0-9A-Fa-f]{8}', re.ASCII)


class WireError(Exception):
   """A row that cannot be encoded, or a wire record that cannot be accepted."""


def wire_text(value):
   """A value as the wire carries it: None is '', and every NUL is removed."""
   if value is None:
      return ''
   return value.replace('\0', '')


def crc_text(crc):
   """The checksum member's text: 8 upper-case hex digits."""
   return '%08X' % crc


class WireCodec:
   """Encode and decode rows over one column list (columns.json's entries)."""

   def __init__(self, columns):
      self.names = [c['name'] for c in columns]
      self.is_num = [bool(c['num']) for c in columns]
      self.defaults = [c['def'] for c in columns]
      if len(self.names) > MAX_COLUMNS:
         raise WireError('a wire record has at most %d columns: the tag is one '
                         'byte' % MAX_COLUMNS)
      if CRC_MEMBER in self.names:
         raise WireError('"%s" is the checksum\'s member, not a column name'
                         % CRC_MEMBER)
      if len(set(self.names)) != len(self.names) or '' in self.names:
         raise WireError('a wire column name must be present and unique')
      self._index = {n: i for i, n in enumerate(self.names)}

   def default_values(self):
      return list(self.defaults)

   def _check_length(self, values):
      if len(values) != len(self.names):
         raise WireError('a wire row holds %d values for %d columns'
                         % (len(values), len(self.names)))

   # ---------------------------------------------------------------- checksum

   def canonical(self, values):
      """The canonical stream of a row (values are used exactly as given)."""
      self._check_length(values)
      out = bytearray()
      for i, value in enumerate(values):
         try:
            b = value.encode('utf-8')
         except UnicodeEncodeError:
            # A lone surrogate (JSON "\ud800"): not text the wire can carry.
            raise WireError('column %s holds a lone surrogate' % self.names[i])
         if len(b) > MAX_VALUE_BYTES:
            raise WireError('column %s is %d bytes; a wire value is at most %d'
                            % (self.names[i], len(b), MAX_VALUE_BYTES))
         out += bytes([i + 1, len(b) & 0xFF, (len(b) >> 8) & 0xFF])
         out += b
      return bytes(out)

   def crc(self, values):
      return zlib.crc32(self.canonical(values)) & 0xFFFFFFFF

   # ------------------------------------------------------------------ encode

   def encode(self, values, omit=True):
      """The JSON text of a row, with its checksum.

      omit True leaves out a field equal to its default; False names every
      field.  NULs are stripped first.  Raises WireError for a numeric value
      that is not canonical digits.
      """
      self._check_length(values)
      values = [wire_text(v) for v in values]
      obj = {}
      for i, value in enumerate(values):
         if omit and value == self.defaults[i]:
            continue
         if self.is_num[i]:
            if value == '':
               obj[self.names[i]] = None
            else:
               number = serverstore.try_canonical_int64(value)
               if number is None:
                  raise WireError('column %s is numeric and holds %r'
                                  % (self.names[i], value))
               obj[self.names[i]] = number
         else:
            obj[self.names[i]] = value
      obj[CRC_MEMBER] = crc_text(self.crc(values))
      return json.dumps(obj, ensure_ascii=False, separators=(',', ':'))

   # ------------------------------------------------------------------ decode

   def decode(self, text):
      """(values, stated) from a JSON text.

      stated is the checksum the record carries as an int, or None when it has
      no well-formed "k".  Raises WireError when the text is not one JSON
      object, when a member's type is wrong, or when a numeric column holds
      anything but canonical digits.  Does NOT compare the checksum: see
      decode_verified.
      """
      try:
         obj = json.loads(text)
      except (ValueError, RecursionError) as e:
         raise WireError('a wire record is not JSON: %s' % e)
      if not isinstance(obj, dict):
         raise WireError('a wire record is not one JSON object')
      values = self.default_values()
      stated = None
      for name, member in obj.items():
         if name == CRC_MEMBER:
            if isinstance(member, str) and _CRC_TEXT.fullmatch(member):
               stated = int(member, 16)
            continue
         at = self._index.get(name)
         if at is None:
            continue
         values[at] = self._member_text(name, member)
      for i, value in enumerate(values):
         if self.is_num[i] and value != '':
            if serverstore.try_canonical_int64(value) is None:
               raise WireError('column %s is numeric and holds %r'
                               % (self.names[i], value))
      return values, stated

   def _member_text(self, name, member):
      if member is None:
         return ''
      if isinstance(member, bool):
         raise WireError('column %s holds a JSON boolean' % name)
      if isinstance(member, str):
         return wire_text(member)
      if isinstance(member, int):
         return str(member)
      raise WireError('column %s holds a value of type %s'
                      % (name, type(member).__name__))

   def decode_verified(self, text):
      """The row's values, after the checksum agrees.  Raises WireError for
      anything decode refuses, a missing or malformed "k", or a checksum that
      does not match the values received."""
      values, stated = self.decode(text)
      if stated is None:
         raise WireError('a wire record has no well-formed checksum')
      if stated != self.crc(values):
         raise WireError('bad checksum: the record says %s, its values give %s'
                         % (crc_text(stated), crc_text(self.crc(values))))
      return values
