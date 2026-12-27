"""Reading tabular files, shared by bank statement, FX and price imports.

* :mod:`app.tabular.errors` - file and row error codes.
* :mod:`app.tabular.parsing` - strict cell parsers (numbers, dates, text, currencies).
* :mod:`app.tabular.reader` - CSV records with limits, header lookup and row error collection.

What differs between importers (how header names are normalized, whether comments are skipped,
which cells are blank) stays in each importer and is passed in.
"""
