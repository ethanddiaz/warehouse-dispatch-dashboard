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
    # Base líquida
    ("Liquido para granizados", "Base Liquido", "Caja (4 bolsas x 6L)", "oz servidas", round(SERVED_OZ_PER_BOX, 2), 200000, 15.0),
    # Toppings / Dulces
    ("Gomas", "Topping", "Bolsa Trolli 1kg (165 und)", "gomas", 165.0, 16500, 10.0),
    ("Xballs", "Topping", "Tarro 1kg (40 cdas)", "cucharadas", 40.0, 22000, 10.0),
    ("Candys", "Topping", "Paquete x30 und", "candys", 30.0, 7500, 12.0),
    ("Banderas", "Topping", "Paquete x260 und", "banderas", 260.0, 39000, 5.0),
    ("Sandias", "Topping", "Bolsa x100 und", "sandias", 100.0, 25000, 6.0),
    ("Bombones", "Topping", "Bolsa x50 und", "bombones", 50.0, 5000, 8.0),
    # Empaque: Vasos térmicos de icopor por caja mayorista (500, 1000 o 2000 und)
    ("Vaso Icopor 8oz", "Empaque", "Caja x2.000 und", "vasos", 2000.0, 380000, 2.0),
    ("Vaso Icopor 12oz", "Empaque", "Caja x1.000 und", "vasos", 1000.0, 220000, 3.0),
    ("Vaso Icopor 16oz", "Empaque", "Caja x1.000 und", "vasos", 1000.0, 260000, 3.0),
    ("Vaso Icopor 20oz", "Empaque", "Caja x500 und", "vasos", 500.0, 230000, 3.0),
    ("Vaso Icopor 24oz", "Empaque", "Caja x500 und", "vasos", 500.0, 270000, 2.0),
    ("Vaso Icopor 32oz", "Empaque", "Caja x500 und", "vasos", 500.0, 330000, 2.0),
]

PRICING_CATALOG = [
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

# Receta BOM completa: 1 vaso de icopor + toppings exactos
DRINK_RECIPES = [
    ("8oz", "Vaso Icopor 8oz", 1.0), ("8oz", "Xballs", 1.0), ("8oz", "Gomas", 2.0), ("8oz", "Bombones", 1.0),
    ("12oz", "Vaso Icopor 12oz", 1.0), ("12oz", "Xballs", 1.0), ("12oz", "Gomas", 3.0), ("12oz", "Bombones", 1.0),
    ("16oz", "Vaso Icopor 16oz", 1.0), ("16oz", "Xballs", 1.0), ("16oz", "Gomas", 4.0), ("16oz", "Candys", 1.0),
    ("20oz", "Vaso Icopor 20oz", 1.0), ("20oz", "Xballs", 1.5), ("20oz", "Gomas", 4.0), ("20oz", "Candys", 1.0), ("20oz", "Banderas", 1.0),
    ("24oz", "Vaso Icopor 24oz", 1.0), ("24oz", "Xballs", 2.0), ("24oz", "Gomas", 5.0), ("24oz", "Candys", 1.0), ("24oz", "Banderas", 1.0), ("24oz", "Sandias", 1.0),
    ("32oz", "Vaso Icopor 32oz", 1.0), ("32oz", "Xballs", 2.0), ("32oz", "Gomas", 5.0), ("32oz", "Candys", 1.0), ("32oz", "Banderas", 1.0), ("32oz", "Sandias", 1.0),
]

ADDON_PRICES = [
    ("3 Gomas Extra", "Gomas", 3.0, 500),
    ("1 Candy Extra", "Candys", 1.0, 500),
    ("1 Bandera Extra", "Banderas", 1.0, 500),
    ("1 Sandia Extra", "Sandias", 1.0, 500),
    ("1 Bombon Extra", "Bombones", 1.0, 200),
    ("1 Cucharada Perlas Extra", "Xballs", 1.0, 1000),
]

SPANISH_DAYS = ["Lunes", "Martes", "Miercoles", "Jueves", "Viernes", "Sabado", "Domingo"]


def get_supply_variant_label(supply_name: str, requested_variant: str = "Dulces") -> str:
    if supply_name == "Liquido para granizados":
        return "Sin Licor" if requested_variant == "Sin Licor" else "Con Licor"
    if supply_name.startswith("Vaso Icopor"):
        return "Vasos"
    return "Dulces"


def compute_drink_unit_cost(size_oz: str, drink_type: str, avg_bag_cost_licor: float = 50000.0) -> float:
    vol_oz = float(size_oz.replace("oz", ""))
    bag_cost = avg_bag_cost_licor if drink_type == "Con Licor" else avg_bag_cost_licor * 0.70
    cost_per_served_oz = bag_cost / SERVED_OZ_PER_BAG
    liquid_cost = vol_oz * cost_per_served_oz

    supply_unit_costs = {
        s[0]: s[5] / s[4] for s in SUPPLIES_CATALOG if s[0] != "Liquido para granizados"
    }
    bom_cost = sum(
        qty * supply_unit_costs[sup]
        for sz, sup, qty in DRINK_RECIPES
        if sz == size_oz
    )
    return liquid_cost + bom_cost


def calculate_sale_financials(
    size_oz: str,
    drink_type: str,
    units_sold: int,
    sale_date: datetime,
    addon_name: str | None = None,
) -> tuple[int, int, int, int, int]:
    price_row = next(r for r in PRICING_CATALOG if r[0] == size_oz and r[2] == drink_type)
    _, _, _, reg_price, promo_pair_price = price_row

    weekday = sale_date.weekday()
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


def consume_bodega_fefo(
    conn: sqlite3.Connection,
    supply_name: str,
    drink_variant: str,
    qty_needed: float,
) -> str:
    cur = conn.cursor()
    cur.execute(
        """SELECT invoice_id, invoice_number, remaining_qty, expiration_date
           FROM purchase_invoices
           WHERE supply_name = ? AND drink_variant = ? AND remaining_qty > 0
           ORDER BY expiration_date ASC, invoice_id ASC""",
        (supply_name, drink_variant),
    )
    batches = cur.fetchall()
    total_available = round(sum(float(b[2]) for b in batches), 4)

    if qty_needed > total_available + 1e-6:
        raise ValueError(
            f"Stock insuficiente en Bodega Central para {supply_name} ({drink_variant}). "
            f"Disponible: {int(total_available)} cajas/paq, Solicitado: {qty_needed:g}"
        )

    to_deduct = float(qty_needed)
    trace_parts = []
    for inv_id, inv_num, rem_qty, exp_dt in batches:
        if to_deduct <= 1e-6:
            break
        rem = float(rem_qty)
        taken = min(rem, to_deduct)
        new_rem = round(rem - taken, 4)
        cur.execute(
            "UPDATE purchase_invoices SET remaining_qty = ? WHERE invoice_id = ?",
            (new_rem, inv_id),
        )
        trace_parts.append(f"{inv_num} ({taken:g}, vto {exp_dt})")
        to_deduct = round(to_deduct - taken, 4)

    return "; ".join(trace_parts)


def initialize_database(force_reset: bool = True, db_path: str = DB_PATH) -> None:
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    if force_reset and os.path.exists(db_path):
        os.remove(db_path)

    conn = sqlite3.connect(db_path)
    cur = conn.cursor()

    with open(SQL_SCHEMA_PATH, "r", encoding="utf-8") as f:
        cur.executescript(f.read())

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
    start_date = datetime(2026, 10, 15)

    inv_num = 2001
    restock_days = [0, 10, 20, 30, 40, 50]

    # Cantidades de abastecimiento calibradas para cubrir 60 días de ventas y dejar stock positivo real
    topping_purchase_plan = {
        "Gomas": (58, 52),       # Compra 58 bolsas por ciclo, despacha 52 a sede -> ~312 bolsas en 60 días (~51.480 gomas)
        "Xballs": (48, 42),      # Compra 48 tarros por ciclo, despacha 42 -> ~252 tarros (~10.080 cucharadas)
        "Candys": (52, 46),      # Compra 52 paq por ciclo, despacha 46 -> ~276 paq (~8.280 candys)
        "Banderas": (12, 10),    # Compra 12 paq por ciclo, despacha 10 -> ~60 paq (~15.600 banderas)
        "Sandias": (14, 11),     # Compra 14 bolsas por ciclo, despacha 11 -> ~66 bolsas (~6.600 sandías)
        "Bombones": (28, 24),    # Compra 28 bolsas por ciclo, despacha 24 -> ~144 bolsas (~7.200 bombones)
    }

    for idx, day_offset in enumerate(restock_days):
        curr_dt = start_date + timedelta(days=day_offset)
        date_str = curr_dt.strftime("%Y-%m-%d")

        for loc_name, monthly_quota, _ in locations:
            # 6 ciclos en 60 días = 2 meses completos de cupo
            boxes_batch = int(round(monthly_quota / 3.0)) + 4
            licor_boxes = int(round(boxes_batch * (0.76 if loc_name == "Cuadra Play" else 0.62)))
            sin_licor_boxes = boxes_batch - licor_boxes

            bag_cost_licor = int(rng.integers(42, 59)) * 1000
            box_cost_licor = bag_cost_licor * 4
            box_cost_sin_licor = int(round(box_cost_licor * 0.70))
            exp_liq = (curr_dt + timedelta(days=45 if idx > 0 else 18)).strftime("%Y-%m-%d")

            # Factura + Despacho FEFO Con Licor
            cur.execute(
                """INSERT INTO purchase_invoices
                   (invoice_number, invoice_date, buyer_location, supply_name, drink_variant, purchase_qty, remaining_qty, unit_cost_cop, total_cost_cop, expiration_date)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (f"FAC-{inv_num}", date_str, loc_name, "Liquido para granizados", "Con Licor", licor_boxes, licor_boxes, box_cost_licor, licor_boxes * box_cost_licor, exp_liq),
            )
            inv_num += 1
            disp_lic = float(max(1, licor_boxes - 2))
            trace_lic = consume_bodega_fefo(conn, "Liquido para granizados", "Con Licor", disp_lic)
            cur.execute(
                """INSERT INTO dispatch_movements
                   (movement_date, origin, destination, supply_name, drink_variant, dispatched_purchase_qty, source_invoices_trace, status)
                   VALUES (?, 'Bodega Central', ?, 'Liquido para granizados', 'Con Licor', ?, ?, 'Entregado')""",
                (date_str, loc_name, disp_lic, trace_lic),
            )

            # Factura + Despacho FEFO Sin Licor
            cur.execute(
                """INSERT INTO purchase_invoices
                   (invoice_number, invoice_date, buyer_location, supply_name, drink_variant, purchase_qty, remaining_qty, unit_cost_cop, total_cost_cop, expiration_date)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (f"FAC-{inv_num}", date_str, loc_name, "Liquido para granizados", "Sin Licor", sin_licor_boxes, sin_licor_boxes, box_cost_sin_licor, sin_licor_boxes * box_cost_sin_licor, exp_liq),
            )
            inv_num += 1
            disp_sin = float(max(1, sin_licor_boxes - 2))
            trace_sin = consume_bodega_fefo(conn, "Liquido para granizados", "Sin Licor", disp_sin)
            cur.execute(
                """INSERT INTO dispatch_movements
                   (movement_date, origin, destination, supply_name, drink_variant, dispatched_purchase_qty, source_invoices_trace, status)
                   VALUES (?, 'Bodega Central', ?, 'Liquido para granizados', 'Sin Licor', ?, ?, 'Entregado')""",
                (date_str, loc_name, disp_sin, trace_sin),
            )

            # Toppings (Dulces) y Empaque (Vasos Icopor)
            for sup_name, category, _, _, _, base_cost, _ in SUPPLIES_CATALOG[1:]:
                if category == "Empaque":
                    pkg_qty = 2 if sup_name in ("Vaso Icopor 8oz", "Vaso Icopor 24oz", "Vaso Icopor 32oz") else 3
                    disp_qty = float(max(1, pkg_qty - 1))
                    exp_item = (curr_dt + timedelta(days=365)).strftime("%Y-%m-%d")
                else:
                    pkg_qty, disp_base = topping_purchase_plan[sup_name]
                    disp_qty = float(disp_base)
                    exp_item = (curr_dt + timedelta(days=60 if idx > 1 else 22)).strftime("%Y-%m-%d")

                variant_lbl = get_supply_variant_label(sup_name)
                cur.execute(
                    """INSERT INTO purchase_invoices
                       (invoice_number, invoice_date, buyer_location, supply_name, drink_variant, purchase_qty, remaining_qty, unit_cost_cop, total_cost_cop, expiration_date)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (f"FAC-{inv_num}", date_str, loc_name, sup_name, variant_lbl, pkg_qty, pkg_qty, base_cost, pkg_qty * base_cost, exp_item),
                )
                inv_num += 1
                trace_item = consume_bodega_fefo(conn, sup_name, variant_lbl, disp_qty)
                cur.execute(
                    """INSERT INTO dispatch_movements
                       (movement_date, origin, destination, supply_name, drink_variant, dispatched_purchase_qty, source_invoices_trace, status)
                       VALUES (?, 'Bodega Central', ?, ?, ?, ?, ?, 'Entregado')""",
                    (date_str, loc_name, sup_name, variant_lbl, disp_qty, trace_item),
                )

    # Ventas diarias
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
                tx_count = int(rng.integers(135, 185)) if weekday >= 4 else int(rng.integers(65, 100))
                licor_prob = 0.78
            elif loc_name == "Cabecera":
                tx_count = int(rng.integers(100, 140))
                licor_prob = 0.62
            else:
                tx_count = int(rng.integers(95, 135))
                licor_prob = 0.58

            for _ in range(tx_count):
                drink_type = "Con Licor" if rng.random() < licor_prob else "Sin Licor"
                size_oz = py_rng.choices(sizes, weights=size_weights)[0]

                if drink_type == "Con Licor" and weekday in (0, 1, 2):
                    units = int(py_rng.choices([2, 4, 1], weights=[0.68, 0.18, 0.14])[0])
                else:
                    units = int(py_rng.choices([1, 2, 3], weights=[0.66, 0.24, 0.10])[0])

                addon_chosen = py_rng.choice(addon_names) if rng.random() < 0.20 else None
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

    # Retiros / Mermas iniciales
    trace_bodega_waste = consume_bodega_fefo(conn, "Sandias", "Dulces", 1.0)
    waste_rows = [
        ("2026-11-05", "Cañaveral", "Gomas", "Dulces", 2.0, 16500, 33000, "Vencimiento"),
        ("2026-11-14", "Cabecera", "Liquido para granizados", "Sin Licor", 1.0, 140000, 140000, "Daño en Punto"),
        ("2026-11-22", "Cuadra Play", "Xballs", "Dulces", 2.0, 22000, 44000, "Vencimiento"),
        ("2026-12-01", "Bodega Central", "Sandias", "Dulces", 1.0, 25000, 25000, f"Daño en Bodega [{trace_bodega_waste}]"),
        ("2026-12-08", "Cuadra Play", "Vaso Icopor 16oz", "Vasos", 1.0, 260000, 260000, "Daño en Punto (caja humedecida)"),
    ]
    cur.executemany(
        """INSERT INTO waste_shrinkage
           (waste_date, location_name, supply_name, drink_variant, removed_purchase_qty, unit_cost_cop, total_loss_cop, reason)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        waste_rows,
    )

    conn.commit()
    conn.close()
    print(f"[OK] SQLite database initialized with positive exact stock at {db_path}")


if __name__ == "__main__":
    initialize_database(force_reset=True)
