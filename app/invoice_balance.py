"""Read-only balance for an invoice aliased as i. A requested deposit isn't a payment."""

OUTSTANDING_CENTS = """CASE i.status
    WHEN 'paid' THEN 0
    WHEN 'deposit_paid' THEN i.total_cents - i.deposit_cents
    ELSE i.total_cents END"""
