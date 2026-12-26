"""Ledger domain: double-entry journal, posting service, corrections and routes.

* ``models`` / ``enums`` - tables and enums; DB invariants live in the initial migration.
* ``domain`` - pure draft validation, book-currency conversion, balance and reversal math.
* ``service`` - controlled writes in the caller's transaction: ``post_entry``,
  ``reverse_entry``, ``correct_entry``, accounts, opening balances, system accounts.
* ``routes`` - ``/api/v1/accounts`` and ``/api/v1/transactions``.
"""
