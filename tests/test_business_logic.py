import os
import sqlite3
import sys
from datetime import datetime
import pytest

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from src.init_database import (
    SERVED_OZ_PER_BAG,
    SERVED_OZ_PER_BOX,
    calculate_sale_financials,
    consume_bodega_fefo,
    get_supply_variant_label,
    initialize_database,
)


def test_freezing_expansion_yield():
    assert round(SERVED_OZ_PER_BAG, 2) == 223.17
    assert round(SERVED_OZ_PER_BOX, 2) == 892.69


def test_supply_variant_labels():
    assert get_supply_variant_label("Liquido para granizados", "Con Licor") == "Con Licor"
    assert get_supply_variant_label("Liquido para granizados", "Sin Licor") == "Sin Licor"
    assert get_supply_variant_label("Gomas") == "Dulces"
    assert get_supply_variant_label("Vaso Icopor 16oz") == "Vasos"


def test_monday_to_wednesday_2x_promo_pricing():
    monday = datetime(2026, 12, 14)   # Lunes
    friday = datetime(2026, 12, 18)   # Viernes

    promo_mon, _, rev_mon, _, _ = calculate_sale_financials("16oz", "Con Licor", 2, monday)
    assert promo_mon == 1
    assert rev_mon == 24000

    promo_fri, _, rev_fri, _, _ = calculate_sale_financials("16oz", "Con Licor", 2, friday)
    assert promo_fri == 0
    assert rev_fri == 32000


def test_non_alcoholic_no_2x_promo():
    monday = datetime(2026, 12, 14)
    promo_flag, _, rev, _, _ = calculate_sale_financials("16oz", "Sin Licor", 2, monday)
    assert promo_flag == 0
    assert rev == 24000


def test_fefo_batch_deduction_and_insufficient_stock(tmp_path):
    test_db = str(tmp_path / "test_warehouse.db")
    initialize_database(force_reset=True, db_path=test_db)

    conn = sqlite3.connect(test_db)
    cur = conn.cursor()
    cur.execute(
        """INSERT INTO purchase_invoices
           (invoice_number, invoice_date, buyer_location, supply_name, drink_variant, purchase_qty, remaining_qty, unit_cost_cop, total_cost_cop, expiration_date)
           VALUES ('LOT-LATE', '2026-12-10', 'Cabecera', 'TestItem', 'Dulces', 5, 5, 10000, 50000, '2027-03-01')"""
    )
    cur.execute(
        """INSERT INTO purchase_invoices
           (invoice_number, invoice_date, buyer_location, supply_name, drink_variant, purchase_qty, remaining_qty, unit_cost_cop, total_cost_cop, expiration_date)
           VALUES ('LOT-EARLY', '2026-12-11', 'Cabecera', 'TestItem', 'Dulces', 3, 3, 10000, 30000, '2027-01-05')"""
    )
    conn.commit()

    trace = consume_bodega_fefo(conn, "TestItem", "Dulces", 4.0)
    assert "LOT-EARLY (3, vto 2027-01-05)" in trace
    assert "LOT-LATE (1, vto 2027-03-01)" in trace

    with pytest.raises(ValueError):
        consume_bodega_fefo(conn, "TestItem", "Dulces", 5.0)
    conn.close()
