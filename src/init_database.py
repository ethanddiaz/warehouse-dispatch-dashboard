import os
import random
import sqlite3
from datetime import datetime, timedelta
import numpy as np


BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SQL_SCHEMA_PATH = os.path.join(BASE_DIR, "sql", "schema_and_kpis.sql")
DB_PATH = os.path.join(BASE_DIR, "data", "warehouse_operations.db")


# 1 bolsa = 6L (~202.88 oz) + ~10% expansión al congelarse = ~6.6L (~223.17 oz servidas)
# 1 caja = 4 bolsas -> ~892.69 oz servidas por caja
SERVED_OZ_PER_BAG = 6.0 * 33.814 * 1.10
SERVED_OZ_PER_BOX = SERVED_OZ_PER_BAG * 4.0

SUPPLIES_CATALOG = [
    # (supply_name, category, purchase_unit, consumption_unit, yield_per_purchase_unit, default_purchase_cost_cop, min_stock_alert)
    ("Liquido para granizados", "Base Liquido", "Caja (4 bolsas x 6L)", "oz_servidas", round(SERVED_OZ_PER_BOX, 2), 200000, 15.0),
    ("Gomas", "Topping", "Bolsa Trolli 1kg (~165 und)", "unidades", 165.0, 16500, 8.0),
    ("Xballs", "Topping", "Tarro 1kg (~40 cdas)", "cucharadas", 40.0, 22000, 8.0),
    ("Candys", "Topping", "Paquete x30 und", "unidades", 30.0, 7500, 10.0),
    ("Banderas", "Topping", "Paquete x260 und", "unidades", 260.0, 39000, 4.0),
    ("Sandias", "Topping", "Bolsa x100 und", "unidades", 100.0, 25000, 5.0),
    ("Bombones", "Topping", "Bolsa x50 und", "unidades", 50.0, 5000, 6.0),
]

PRICING_CATALOG = [
    # (size_oz, size_volume_oz, drink_type, regular_unit_price_cop, promo_2x_pair_price_cop)
    ("8oz", 8.0, "Con Licor", 8000, 12000),
    ("12oz", 12.0, "Con Licor", 12000, 18000),
    ("16oz", 16.0, "Con Licor", 16000, 24000),
    ("20oz", 20.0, "Con Licor", 20000, 30000),
    ("24oz", 24.0, "Con Licor", 24000, 36000),
    ("32oz", 32.0, "Con Licor", 32000, 48000),
    ("8oz", 8.0, "Sin Licor", 6000, None),
    ("12oz", 12.0, "Sin Licor", 9000, None),
    ("16oz", 16.0, "Sin Licor", 12000, None),
    ("20oz", 20.0, "Sin Licor", 15000, None),
    ("24oz", 24.0, "Sin Licor", 18000, None),
    ("32oz", 32.0, "Sin Licor", 24000, None),
]

# Receta exacta por tamaño de vaso
DRINK_RECIPES = [
    # 8oz: 1 cda perlas, 2 gomas, 1 bombón
    ("8oz", "Xballs", 1.0), ("8oz", "Gomas", 2.0), ("8oz", "Bombones", 1.0),
    # 12oz: 1 cda perlas, 3 gomas, 1 bombón
    ("12oz", "Xballs", 1.0), ("12oz", "Gomas", 3.0), ("12oz", "Bombones", 1.0),
    # 16oz: 1 cda perlas, 4 gomas, 1 candy
    ("16oz", "Xballs", 1.0), ("16oz", "Gomas", 4.0), ("16oz", "Candys", 1.0),
    # 20oz: 1.5 cdas perlas, 4 gomas, 1 candy, 1 bandera
    ("20oz", "Xballs", 1.5), ("20oz", "Gomas", 4.0), ("20oz", "Candys", 1.0), ("20oz", "Banderas", 1.0),
    # 24oz: 2 cdas perlas, 5 gomas, 1 candy, 1 bandera, 1 sandía
    ("24oz", "Xballs", 2.0), ("24oz", "Gomas", 5.0), ("24oz", "Candys", 1.0), ("24oz", "Banderas", 1.0), ("24oz", "Sandias", 1.0),
    # 32oz: 2 cdas perlas, 5 gomas, 1 candy, 1 bandera, 1 sandía
    ("32oz", "Xballs", 2.0), ("32oz", "Gomas", 5.0), ("32oz", "Candys", 1.0), ("32oz", "Banderas", 1.0), ("32oz", "Sandias", 1.0),
]

# Precios de adiciones extra al público
ADDON_PRICES = [
    ("3 Gomas Extra", "Gomas", 3.0, 500),
    ("1 Candy Extra", "Candys", 1.0, 500),
    ("1 Bandera Extra", "Banderas", 1.0, 500),
    ("1 Sandia Extra", "Sandias", 1.0, 500),
    ("1 Bombon Extra", "Bombones", 1.0, 200),
    ("1 Cucharada Perlas Extra", "Xballs", 1.0, 1000),
]

SPANISH_DAYS = ["Lunes", "Martes", "Miercoles", "Jueves", "Viernes", "Sabado", "Domingo"]


def compute_drink_unit_cost(size_oz: str, drink_type: str, avg_bag_cost_licor: float = 50000.0) -> float:
    """Calcula el costo real de producción de 1 vaso (líquido congelado + toppings de receta)."""
    vol_oz = float(size_oz.replace("oz", ""))
    bag_cost = avg_bag_cost_licor if drink_type == "Con Licor" else avg_bag_cost_licor * 0.70
    cost_per_served_oz = bag_cost / SERVED_OZ_PER_BAG
    liquid_cost = vol_oz * cost_per_served_oz

    supply_unit_costs = {
        s[0]: s[5] / s[4] for s in SUPPLIES_CATALOG if s[0] != "Liquido para granizados"
    }
    topping_cost = sum(
        qty * supply_unit_costs[sup]
        for sz, sup, qty in DRINK_RECIPES
        if sz == size_oz
    )
    return liquid_cost + topping_cost


def calculate_sale_financials(
    size_oz: str,
    drink_type: str,
    units_sold: int,
    sale_date: datetime,
    addon_name: str | None = None,
) -> tuple[int, int, int, int, int]:
    """Retorna (promo_flag, addon_rev, gross_rev, cogs, net_profit)."""
    price_row = next(r for r in PRICING_CATALOG if r[0] == size_oz and r[2] == drink_type)
    _, _, _, reg_price, promo_pair_price = price_row

    weekday = sale_date.weekday()  # 0=Lunes, 1=Martes, 2=Miercoles
    is_promo = (drink_type == "Con Licor") and (weekday in (0, 1, 2)) and (units_sold >= 2)

    if is_promo and promo_pair_price is not None:
        pairs = units_sold // 2
        rem = units_sold % 2
        drink_rev = (pairs * promo_pair_price) + (rem * reg_price)
        promo_flag = 1
    else:
        drink_rev = units_sold * reg_price
        promo_flag = 0

    addon_rev = 0
    addon_cogs = 0.0
    if addon_name:
        addon_row = next(a for a in ADDON_PRICES if a[0] == addon_name)
        _, sup_name, qty_units, sale_price = addon_row
        addon_rev = sale_price
        sup_row = next(s for s in SUPPLIES_CATALOG if s[0] == sup_name)
        addon_cogs = qty_units * (sup_row[5] / sup_row[4])

    base_cogs = compute_drink_unit_cost(size_oz, drink_type) * units_sold
    total_cogs = int(round(base_cogs + addon_cogs))
    gross_rev = drink_rev + addon_rev
    net_profit = gross_rev - total_cogs
    return promo_flag, addon_rev, gross_rev, total_cogs, net_profit


def initialize_database(force_reset: bool = True) -> None:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    if force_reset and os.path.exists(DB_PATH):
        os.remove(DB_PATH)

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    with open(SQL_SCHEMA_PATH, "r", encoding="utf-8") as f:
        cur.executescript(f.read())

    # Cuotas mensuales de cajas por sede: Cabecera 110, Cañaveral 109, Cuadra Play 111
    locations = [
        ("Cabecera", 110, "Zona Comercial / Universitaria"),
        ("Cañaveral", 109, "Centro Comercial / Residencial"),
        ("Cuadra Play", 111, "Zona Nocturna / Entretenimiento"),
    ]
    cur.executemany(
        "INSERT INTO locations (location_name, monthly_box_quota, zone_type) VALUES (?, ?, ?)",
        locations,
    )
    cur.executemany(
        """INSERT INTO supplies
           (supply_name, category, purchase_unit, consumption_unit, yield_per_purchase_unit, default_purchase_cost_cop, min_stock_alert)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        SUPPLIES_CATALOG,
    )
    cur.executemany(
        """INSERT INTO product_pricing
           (size_oz, size_volume_oz, drink_type, regular_unit_price_cop, promo_2x_pair_price_cop)
           VALUES (?, ?, ?, ?, ?)""",
        PRICING_CATALOG,
    )
    cur.executemany(
        "INSERT INTO drink_recipes (size_oz, supply_name, qty_per_drink) VALUES (?, ?, ?)",
        DRINK_RECIPES,
    )
    cur.executemany(
        "INSERT INTO addon_prices (addon_name, supply_name, qty_consumption_units, addon_sale_price_cop) VALUES (?, ?, ?, ?)",
        ADDON_PRICES,
    )

    rng = np.random.default_rng(42)
    py_rng = random.Random(42)
    start_date = datetime(2026, 10, 15)  # 60 días (2 meses operativos)

    invoices = []
    dispatches = []
    inv_num = 2001

    restock_days = [0, 10, 20, 30, 40, 50]
    for idx, day_offset in enumerate(restock_days):
        curr_dt = start_date + timedelta(days=day_offset)
        date_str = curr_dt.strftime("%Y-%m-%d")

        for loc_name, monthly_quota, _ in locations:
            boxes_batch = int(round(monthly_quota / 3.0))
            licor_boxes = int(round(boxes_batch * (0.78 if loc_name == "Cuadra Play" else 0.62)))
            sin_licor_boxes = boxes_batch - licor_boxes

            bag_cost_licor = int(rng.integers(42, 59)) * 1000
            box_cost_licor = bag_cost_licor * 4
            box_cost_sin_licor = int(round(box_cost_licor * 0.70))

            exp_liq = (curr_dt + timedelta(days=40 if idx > 0 else 18)).strftime("%Y-%m-%d")

            invoices.append((
                f"FAC-{inv_num}", date_str, loc_name, "Liquido para granizados",
                "Con Licor", licor_boxes, box_cost_licor, licor_boxes * box_cost_licor, exp_liq
            ))
            inv_num += 1
            dispatches.append((date_str, "Bodega Central", loc_name, "Liquido para granizados", "Con Licor", max(1, licor_boxes - 1), "Entregado"))

            invoices.append((
                f"FAC-{inv_num}", date_str, loc_name, "Liquido para granizados",
                "Sin Licor", sin_licor_boxes, box_cost_sin_licor, sin_licor_boxes * box_cost_sin_licor, exp_liq
            ))
            inv_num += 1
            dispatches.append((date_str, "Bodega Central", loc_name, "Liquido para granizados", "Sin Licor", max(1, sin_licor_boxes - 1), "Entregado"))

            for sup_name, _, _, _, _, base_cost, _ in SUPPLIES_CATALOG[1:]:
                pkg_qty = int(rng.integers(8, 16))
                exp_top = (curr_dt + timedelta(days=55 if idx > 1 else 22)).strftime("%Y-%m-%d")
                invoices.append((
                    f"FAC-{inv_num}", date_str, loc_name, sup_name,
                    "N/A", pkg_qty, base_cost, pkg_qty * base_cost, exp_top
                ))
                inv_num += 1
                dispatches.append((date_str, "Bodega Central", loc_name, sup_name, "N/A", max(1, pkg_qty - 2), "Entregado"))

    cur.executemany(
        """INSERT INTO purchase_invoices
           (invoice_number, invoice_date, buyer_location, supply_name, drink_variant, purchase_qty, unit_cost_cop, total_cost_cop, expiration_date)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        invoices,
    )
    cur.executemany(
        """INSERT INTO dispatch_movements
           (movement_date, origin, destination, supply_name, drink_variant, dispatched_purchase_qty, status)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        dispatches,
    )

    sales_rows = []
    sizes = ["8oz", "12oz", "16oz", "20oz", "24oz", "32oz"]
    size_weights = [0.12, 0.24, 0.30, 0.16, 0.11, 0.07]
    addon_names = [a[0] for a in ADDON_PRICES]

    for day_idx in range(60):
        curr_dt = start_date + timedelta(days=day_idx)
        date_str = curr_dt.strftime("%Y-%m-%d")
        weekday = curr_dt.weekday()
        day_name = SPANISH_DAYS[weekday]

        for loc_name, _, _ in locations:
            if loc_name == "Cuadra Play":
                tx_count = int(rng.integers(140, 195)) if weekday >= 4 else int(rng.integers(65, 105))
                licor_prob = 0.80
            elif loc_name == "Cabecera":
                tx_count = int(rng.integers(105, 150))
                licor_prob = 0.62
            else:
                tx_count = int(rng.integers(100, 145))
                licor_prob = 0.58

            for _ in range(tx_count):
                drink_type = "Con Licor" if rng.random() < licor_prob else "Sin Licor"
                size_oz = py_rng.choices(sizes, weights=size_weights)[0]

                if drink_type == "Con Licor" and weekday in (0, 1, 2):
                    units = int(py_rng.choices([2, 4, 1], weights=[0.68, 0.18, 0.14])[0])
                else:
                    units = int(py_rng.choices([1, 2, 3], weights=[0.66, 0.24, 0.10])[0])

                addon_chosen = py_rng.choice(addon_names) if rng.random() < 0.22 else None
                promo_flag, addon_rev, gross_rev, cogs, net_profit = calculate_sale_financials(
                    size_oz, drink_type, units, curr_dt, addon_chosen
                )
                sales_rows.append((
                    date_str, day_name, loc_name, size_oz, drink_type,
                    units, promo_flag, addon_rev, gross_rev, cogs, net_profit
                ))

    cur.executemany(
        """INSERT INTO sales_transactions
           (sale_date, day_of_week, location_name, size_oz, drink_type, units_sold, is_promo_applied, addon_revenue_cop, gross_revenue_cop, cogs_cop, net_profit_cop)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        sales_rows,
    )

    waste_rows = [
        ("2026-11-05", "Cañaveral", "Gomas", "N/A", 2.0, 16500, 33000, "Vencimiento"),
        ("2026-11-14", "Cabecera", "Liquido para granizados", "Sin Licor", 0.5, 140000, 70000, "Daño en Punto"),
        ("2026-11-22", "Cuadra Play", "Xballs", "N/A", 1.5, 22000, 33000, "Vencimiento"),
        ("2026-12-01", "Bodega Central", "Sandias", "N/A", 1.0, 25000, 25000, "Daño en Bodega"),
        ("2026-12-08", "Cuadra Play", "Liquido para granizados", "Con Licor", 0.25, 200000, 50000, "Daño en Punto"),
    ]
    cur.executemany(
        """INSERT INTO waste_shrinkage
           (waste_date, location_name, supply_name, drink_variant, removed_purchase_qty, unit_cost_cop, total_loss_cop, reason)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        waste_rows,
    )

    conn.commit()
    conn.close()
    print(f"[OK] SQLite database initialized at {DB_PATH}")


if __name__ == "__main__":
    initialize_database(force_reset=True)
