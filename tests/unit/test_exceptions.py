from procurement_agent.domain.exceptions import (
    invoice_mismatches,
    supplier_performance,
)


def test_supplier_performance_uses_source_need_by_date() -> None:
    rows = supplier_performance(
        order_items=[
            {
                "name": "line-1",
                "parent": "PO-1",
                "description": "item source_line:1 ordered:10 rejected:0 need_by:2024-01-01",
                "schedule_date": "2024-01-05",
            }
        ],
        orders=[{"name": "PO-1", "supplier": "Slow Co"}],
        receipt_items=[{"parent": "PR-1", "purchase_order_item": "line-1"}],
        receipts=[{"name": "PR-1", "posting_date": "2024-01-11"}],
    )
    assert rows[0].late_lines == 1
    assert rows[0].avg_late_days == 10


def test_invoice_mismatch_flags_price_quantity_and_missing_order() -> None:
    rows = invoice_mismatches(
        invoice_items=[
            {
                "parent": "PINV-1",
                "item_code": "A",
                "qty": 8,
                "rate": 12,
                "purchase_order": "PO-1",
                "po_detail": "line-1",
            },
            {
                "parent": "PINV-2",
                "item_code": "B",
                "qty": 1,
                "rate": 5,
                "purchase_order": "",
                "po_detail": "",
            },
        ],
        invoices=[
            {"name": "PINV-1", "supplier": "A"},
            {"name": "PINV-2", "supplier": "B"},
        ],
        order_items=[{"name": "line-1", "received_qty": 10, "rate": 10}],
    )
    assert [row.reasons for row in rows] == [("quantity", "price"), ("no_purchase_order",)]
