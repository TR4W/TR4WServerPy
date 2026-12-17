columns.json and golden_vectors.json in this folder are BYTE-FOR-BYTE COPIES of
the TR4W tree's files:

   C:\tr4w-d12\tr4w\test\wire\columns.json          (the wire's columns: name, num, def)
   C:\tr4w-d12\tr4w\test\wire\golden_vectors.json   (14 rows over 93 columns; made by
                                                     make_vectors.py in that folder)

Do not edit them here. Regenerate them in the TR4W tree and copy them across.
tests/test_serverstore.py fails when a copy differs from the tree's file, but only
when that tree path exists on the machine running the tests (it is skipped
otherwise, e.g. on the Raspberry Pi).

The design is docs/TR4WSERVER_SQLITE_DESIGN.md (sections 5, 6.3, 6.4, 13) in the
TR4W repository (TR4W/TR4W-D12).
