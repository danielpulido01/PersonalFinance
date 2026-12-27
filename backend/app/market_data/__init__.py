"""Market data: FX and price provider interfaces, FX import and pure FX conversion.

* :mod:`app.market_data.fx` - pure as-of lookup, conversion and executed-conversion helpers.
* :mod:`app.market_data.csv_feed` - how FX and price CSV files are read.
* :mod:`app.market_data.fx_csv` - CSV parsing of FX observations.
* :mod:`app.market_data.fx_store` - revisioned persistence in ``market.fx_rate``.
* :mod:`app.market_data.providers` - ``FxProvider``/``PriceProvider`` protocols.

* :mod:`app.market_data.prices` / ``prices_csv`` / ``price_store`` - instrument end-of-day
  prices: pure as-of lookup, CSV parsing and revisioned persistence (``DbPriceProvider``).
"""
