-- Read-only checks for ledger entries damaged by categorizing a confirmed transfer leg or a
-- share purchase (issue #33). How to run it and read the result: docs/runbook/README.md, section 7.
--
-- No rows = nothing found. Every row names the account, plus the source event (transfer legs) or
-- the instrument (lots) to look at. Sums include reversed entries on purpose: an entry and its
-- reversal net to zero, so only live entries remain.

-- 1. Both legs of a confirmed transfer pass through transfer clearing, so it must net to zero.
SELECT 'transfer_clearing_not_zero' AS check_name,
       a.workspace_id,
       a.id AS account_id,
       a.label AS account_label,
       NULL::uuid AS source_event_id,
       NULL::uuid AS instrument_id,
       p.currency,
       0::numeric AS expected,
       SUM(p.signed_amount_native) AS actual
FROM private.posting p
JOIN private.account a ON a.id = p.account_id AND a.workspace_id = p.workspace_id
WHERE a.subtype = 'transfer_clearing'
GROUP BY a.workspace_id, a.id, a.label, p.currency
HAVING SUM(p.signed_amount_native) <> 0

UNION ALL

-- 2. A confirmed transfer leg whose active entry no longer touches transfer clearing. This also
--    finds pairs with both legs moved, where check 1 is back at zero.
SELECT 'confirmed_transfer_leg_moved',
       m.workspace_id,
       a.id,
       a.label,
       e.id,
       NULL::uuid,
       a.currency,
       NULL::numeric,
       NULL::numeric
FROM private.transfer_match m
JOIN private.source_event e
  ON e.workspace_id = m.workspace_id AND e.id IN (m.event_a, m.event_b)
JOIN private.account a ON a.id = e.account_id AND a.workspace_id = e.workspace_id
WHERE m.status = 'confirmed'
  AND NOT EXISTS (
      SELECT 1
      FROM private.entry_source es
      JOIN private.posting p ON p.entry_id = es.entry_id AND p.workspace_id = es.workspace_id
      JOIN private.account c ON c.id = p.account_id AND c.workspace_id = p.workspace_id
      WHERE es.workspace_id = e.workspace_id
        AND es.source_event_id = e.id
        AND es.active
        AND c.subtype = 'transfer_clearing'
  )

UNION ALL

-- 3. Remaining lot quantity against the ledger quantity, per securities account and instrument.
--    Sales kept for review (unknown basis) and sales of zero-cost lots reduce the lots but not
--    the ledger, so those rows are expected: check for them before treating a row as damage.
SELECT 'open_lots_differ_from_ledger',
       COALESCE(l.workspace_id, q.workspace_id),
       a.id,
       a.label,
       NULL::uuid,
       COALESCE(l.instrument_id, q.instrument_id),
       a.currency,
       COALESCE(l.quantity, 0),
       COALESCE(q.quantity, 0)
FROM (
    SELECT workspace_id, account_id, instrument_id, SUM(remaining_quantity) AS quantity
    FROM private.cost_lot
    GROUP BY workspace_id, account_id, instrument_id
) l
FULL JOIN (
    SELECT workspace_id, account_id, instrument_id, SUM(signed_quantity) AS quantity
    FROM private.posting
    WHERE instrument_id IS NOT NULL
    GROUP BY workspace_id, account_id, instrument_id
) q
  ON q.workspace_id = l.workspace_id
 AND q.account_id = l.account_id
 AND q.instrument_id = l.instrument_id
JOIN private.account a ON a.id = COALESCE(l.account_id, q.account_id)
WHERE COALESCE(l.quantity, 0) <> COALESCE(q.quantity, 0)

ORDER BY 1, 2, 4;
