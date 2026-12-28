"""Ledger domain: double-entry journal, posting service, corrections and read queries.

* ``models`` / ``enums`` - tables and enums; DB invariants live in the initial migration.
* ``domain`` - pure draft validation, book-currency conversion, balance and reversal math.
* ``service`` - controlled writes in the caller's transaction: ``post_entry``,
  ``reverse_entry``, ``correct_entry``, accounts, opening balances, system accounts.
* ``queries`` - lists of accounts and entries, balances and active bookings. The routes are in
  :mod:`app.api.accounts` and :mod:`app.api.transactions`.
"""
