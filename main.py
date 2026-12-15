import io
import math
import os
import sqlite3
from datetime import datetime
from typing import Optional

import pandas as pd
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from src.init_database import (
    DB_PATH,
    SERVED_OZ_PER_BOX,
    SUPPLIES_CATALOG,
    calculate_sale_financials,
    consume_bodega_fefo,
    get_supply_variant_label,
    initialize_database,
)

app = FastAPI(
    title="Warehouse Operations, FEFO Dispatch & Granizados API",
    description="API REST y Dashboard Operativo para Bodega Central y Sedes (Cabecera, Cañaveral, Cuadra Play)",
    version="2.3.0",
)


def get_connection(db_path: str = DB_PATH) -> sqlite3.Connection:
    if not os.path.exists(db_path):
        initialize_database(force_reset=True, db_path=db_path)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def compute_inventory_balances(conn: sqlite3.Connection) -> tuple[pd.DataFrame, pd.DataFrame]:
    invoices = pd.read_sql("SELECT * FROM purchase_invoices", conn)
    dispatches = pd.read_sql("SELECT * FROM dispatch_movements", conn)
    sales = pd.read_sql("SELECT * FROM sales_transactions", conn)
    waste = pd.read_sql("SELECT * FROM waste_shrinkage", conn)
    recipes = pd.read_sql("SELECT * FROM drink_recipes", conn)
    pricing = pd.read_sql("SELECT size_oz, drink_type, size_volume_oz FROM product_pricing", conn)
    supplies = pd.read_sql("SELECT * FROM supplies", conn)

    # Balance Bodega Central basado en lotes FEFO vivos (remaining_qty)
    in_bodega = (
        invoices.groupby(["supply_name", "drink_variant"], as_index=False)
        .agg(purchased_qty=("purchase_qty", "sum"), stock_actual_bodega=("remaining_qty", "sum"))
    )
    out_bodega = (
        dispatches.groupby(["supply_name", "drink_variant"], as_index=False)["dispatched_purchase_qty"]
        .sum()
        .rename(columns={"dispatched_purchase_qty": "dispatched_qty"})
    )
    waste_bodega = (
        waste[waste["location_name"] == "Bodega Central"]
        .groupby(["supply_name", "drink_variant"], as_index=False)["removed_purchase_qty"]
        .sum()
        .rename(columns={"removed_purchase_qty": "wasted_qty"})
    )

    bodega_df = (
        in_bodega.merge(out_bodega, on=["supply_name", "drink_variant"], how="left")
        .merge(waste_bodega, on=["supply_name", "drink_variant"], how="left")
        .merge(supplies[["supply_name", "purchase_unit", "consumption_unit", "yield_per_purchase_unit", "min_stock_alert"]], on="supply_name", how="left")
        .fillna({"dispatched_qty": 0.0, "wasted_qty": 0.0})
    )
    bodega_df["purchased_qty"] = bodega_df["purchased_qty"].round(0).astype(int)
    bodega_df["dispatched_qty"] = bodega_df["dispatched_qty"].round(0).astype(int)
    bodega_df["wasted_qty"] = bodega_df["wasted_qty"].round(0).astype(int)
    bodega_df["cajas_cerradas_bodega"] = bodega_df["stock_actual_bodega"].apply(lambda x: max(0, int(math.floor(x + 1e-6))))
    bodega_df["unidades_exactas_bodega"] = (bodega_df["stock_actual_bodega"] * bodega_df["yield_per_purchase_unit"]).apply(lambda x: max(0, int(round(x))))

    # Consumo por ventas en cada punto (Líquido + Dulces + Vasos de Icopor)
    sales_vol = sales.merge(pricing, on=["size_oz", "drink_type"], how="left")
    sales_vol["oz_consumed"] = sales_vol["units_sold"] * sales_vol["size_volume_oz"]
    liq_consumed = (
        sales_vol.groupby(["location_name", "drink_type"], as_index=False)["oz_consumed"]
        .sum()
        .rename(columns={"location_name": "destination", "drink_type": "drink_variant", "oz_consumed": "units_consumed"})
    )
    liq_consumed["supply_name"] = "Liquido para granizados"

    bom_sales = sales.merge(recipes, on="size_oz", how="inner")
    bom_sales["units_consumed"] = bom_sales["units_sold"] * bom_sales["qty_per_drink"]
    bom_consumed = (
        bom_sales.groupby(["location_name", "supply_name"], as_index=False)["units_consumed"]
        .sum()
        .rename(columns={"location_name": "destination"})
    )
    bom_consumed["drink_variant"] = bom_consumed["supply_name"].apply(get_supply_variant_label)

    all_consumed = pd.concat(
        [
            liq_consumed[["destination", "supply_name", "drink_variant", "units_consumed"]],
            bom_consumed[["destination", "supply_name", "drink_variant", "units_consumed"]],
        ],
        ignore_index=True,
    )

    in_points = (
        dispatches.groupby(["destination", "supply_name", "drink_variant"], as_index=False)["dispatched_purchase_qty"]
        .sum()
    )
    waste_points = (
        waste[waste["location_name"] != "Bodega Central"]
        .groupby(["location_name", "supply_name", "drink_variant"], as_index=False)["removed_purchase_qty"]
        .sum()
        .rename(columns={"location_name": "destination", "removed_purchase_qty": "wasted_pkg"})
    )

    points_df = (
        in_points.merge(all_consumed, on=["destination", "supply_name", "drink_variant"], how="left")
        .merge(waste_points, on=["destination", "supply_name", "drink_variant"], how="left")
        .merge(supplies[["supply_name", "purchase_unit", "consumption_unit", "yield_per_purchase_unit", "min_stock_alert"]], on="supply_name", how="left")
        .fillna({"units_consumed": 0.0, "wasted_pkg": 0.0})
    )

    points_df["unidades_ingresadas"] = (points_df["dispatched_purchase_qty"] - points_df["wasted_pkg"]) * points_df["yield_per_purchase_unit"]
    points_df["unidades_disponibles"] = (points_df["unidades_ingresadas"] - points_df["units_consumed"]).apply(lambda x: max(0, int(round(x))))
    points_df["cajas_enteras_disponibles"] = (points_df["unidades_disponibles"] / points_df["yield_per_purchase_unit"]).apply(lambda x: max(0, int(math.floor(x + 1e-6))))
    points_df["stock_actual_punto"] = (points_df["unidades_disponibles"] / points_df["yield_per_purchase_unit"]).round(2)

    return bodega_df, points_df


# ==================== MODELOS PYDANTIC ====================
class InvoiceCreate(BaseModel):
    invoice_number: str
    invoice_date: str
    buyer_location: str
    supply_name: str
    drink_variant: str = "Dulces"
    purchase_qty: int = Field(..., ge=1)
    bag_cost_licor: int = Field(default=50000, ge=40000, le=60000)
    expiration_date: str


class DispatchCreate(BaseModel):
    movement_date: str
    destination: str
    supply_name: str
    drink_variant: str = "Dulces"
    dispatched_purchase_qty: int = Field(..., ge=1)


class SaleCreate(BaseModel):
    sale_date: str
    location_name: str
    size_oz: str
    drink_type: str
    units_sold: int = Field(..., ge=1)
    addon_name: Optional[str] = None


class WasteCreate(BaseModel):
    waste_date: str
    location_name: str
    supply_name: str
    drink_variant: str = "Dulces"
    removed_purchase_qty: int = Field(..., ge=1)
    reason: str


# ==================== ENDPOINTS REST API ====================
@app.get("/api/dashboard")
def get_dashboard_data(location: str = "ALL"):
    conn = get_connection()
    bodega_df, points_df = compute_inventory_balances(conn)
    profit_df = pd.read_sql("SELECT * FROM vw_location_profitability", conn)
    sales_df = pd.read_sql("SELECT * FROM sales_transactions", conn)
    invoices_df = pd.read_sql("SELECT * FROM purchase_invoices", conn)
    dispatches_df = pd.read_sql("SELECT * FROM dispatch_movements ORDER BY movement_id DESC LIMIT 12", conn)
    waste_df = pd.read_sql("SELECT * FROM waste_shrinkage ORDER BY waste_id DESC LIMIT 15", conn)

    if location != "ALL":
        profit_filtered = profit_df[profit_df["location_name"] == location]
        sales_filtered = sales_df[sales_df["location_name"] == location]
        points_filtered = points_df[points_df["destination"] == location]
    else:
        profit_filtered = profit_df
        sales_filtered = sales_df
        points_filtered = points_df

    kpis = {
        "total_revenue_cop": int(profit_filtered["total_revenue_cop"].sum()),
        "total_cogs_cop": int(profit_filtered["total_cogs_cop"].sum()),
        "waste_loss_cop": int(profit_filtered["waste_loss_cop"].sum()),
        "net_profit_cop": int(profit_filtered["net_profit_after_waste_cop"].sum()),
        "total_drinks": int(profit_filtered["total_drinks_sold"].sum()),
    }

    alerts = []
    low_bodega = bodega_df[bodega_df["cajas_cerradas_bodega"] <= bodega_df["min_stock_alert"]]
    for _, row in low_bodega.iterrows():
        alerts.append({
            "type": "stock",
            "level": "danger",
            "message": f"Stock Bajo en Bodega Central: {row['supply_name']} ({row['drink_variant']}) — Disponible: {int(row['cajas_cerradas_bodega'])} cajas/paq ({int(row['unidades_exactas_bodega']):,} {row['consumption_unit']})",
        })

    low_points = points_df[points_df["cajas_enteras_disponibles"] <= 2]
    for _, row in low_points.head(6).iterrows():
        alerts.append({
            "type": "stock",
            "level": "warning",
            "message": f"Reposición en {row['destination']}: {row['supply_name']} ({row['drink_variant']}) — Quedan {int(row['cajas_enteras_disponibles'])} cajas/paq ({int(row['unidades_disponibles']):,} {row['consumption_unit']})",
        })

    active_lots = invoices_df[invoices_df["remaining_qty"] > 0].copy()
    active_lots["exp_dt"] = pd.to_datetime(active_lots["expiration_date"])
    ref_date = pd.to_datetime("2026-12-14")
    active_lots["days_to_expire"] = (active_lots["exp_dt"] - ref_date).dt.days
    expiring = active_lots[active_lots["days_to_expire"] <= 20].sort_values("days_to_expire")
    for _, row in expiring.head(6).iterrows():
        status_lbl = "VENCIDO" if row["days_to_expire"] < 0 else f"Vence en {int(row['days_to_expire'])} días"
        alerts.append({
            "type": "expiration",
            "level": "danger" if row["days_to_expire"] < 0 else "warning",
            "message": f"Lote FEFO {row['invoice_number']} ({row['supply_name']} - {int(row['remaining_qty'])} disp.): {status_lbl} ({row['expiration_date']})",
        })

    size_chart = (
        sales_filtered.groupby(["size_oz", "drink_type"], as_index=False)["net_profit_cop"]
        .sum()
        .to_dict(orient="records")
    )

    conn.close()
    payload = {
        "kpis": kpis,
        "alerts": alerts,
        "profit_by_location": profit_df.to_dict(orient="records"),
        "profit_by_size": size_chart,
        "bodega_stock": bodega_df.to_dict(orient="records"),
        "points_stock": points_filtered.to_dict(orient="records"),
        "recent_dispatches": dispatches_df.to_dict(orient="records"),
        "recent_waste": waste_df.to_dict(orient="records"),
    }
    return JSONResponse(
        content=payload,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.post("/api/invoices")
def create_invoice(payload: InvoiceCreate):
    conn = get_connection()
    final_var = get_supply_variant_label(payload.supply_name, payload.drink_variant)
    if payload.supply_name == "Liquido para granizados":
        bag_price = payload.bag_cost_licor if final_var == "Con Licor" else int(round(payload.bag_cost_licor * 0.70))
        unit_cost = bag_price * 4
    else:
        match = [s[5] for s in SUPPLIES_CATALOG if s[0] == payload.supply_name]
        if not match:
            conn.close()
            raise HTTPException(status_code=400, detail="Insumo no válido")
        unit_cost = match[0]

    total_cost = int(round(payload.purchase_qty * unit_cost))
    cur = conn.cursor()
    cur.execute(
        """INSERT INTO purchase_invoices
           (invoice_number, invoice_date, buyer_location, supply_name, drink_variant, purchase_qty, remaining_qty, unit_cost_cop, total_cost_cop, expiration_date)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            payload.invoice_number,
            payload.invoice_date,
            payload.buyer_location,
            payload.supply_name,
            final_var,
            payload.purchase_qty,
            payload.purchase_qty,
            unit_cost,
            total_cost,
            payload.expiration_date,
        ),
    )
    conn.commit()
    conn.close()
    return {"status": "ok", "total_cost_cop": total_cost, "variant": final_var}


@app.post("/api/dispatches")
def create_dispatch(payload: DispatchCreate):
    conn = get_connection()
    final_var = get_supply_variant_label(payload.supply_name, payload.drink_variant)
    try:
        fefo_trace = consume_bodega_fefo(
            conn, payload.supply_name, final_var, float(payload.dispatched_purchase_qty)
        )
    except ValueError as exc:
        conn.close()
        raise HTTPException(status_code=400, detail=str(exc))

    cur = conn.cursor()
    cur.execute(
        """INSERT INTO dispatch_movements
           (movement_date, origin, destination, supply_name, drink_variant, dispatched_purchase_qty, source_invoices_trace, status)
           VALUES (?, 'Bodega Central', ?, ?, ?, ?, ?, 'Entregado')""",
        (payload.movement_date, payload.destination, payload.supply_name, final_var, payload.dispatched_purchase_qty, fefo_trace),
    )
    conn.commit()
    conn.close()
    return {"status": "ok", "fefo_trace": fefo_trace, "variant": final_var}


@app.post("/api/sales")
def create_sale(payload: SaleCreate):
    conn = get_connection()
    _, points_df = compute_inventory_balances(conn)
    loc_stock = points_df[points_df["destination"] == payload.location_name]

    # 1. Validar stock de líquido en la sede
    vol_needed = float(payload.size_oz.replace("oz", "")) * payload.units_sold
    liq_row = loc_stock[(loc_stock["supply_name"] == "Liquido para granizados") & (loc_stock["drink_variant"] == payload.drink_type)]
    liq_avail = int(liq_row["unidades_disponibles"].sum()) if not liq_row.empty else 0
    if vol_needed > liq_avail:
        conn.close()
        raise HTTPException(
            status_code=400,
            detail=f"Stock insuficiente en {payload.location_name}: faltan oz de Liquido ({payload.drink_type}). Disponible: {liq_avail} oz, Requerido: {int(vol_needed)} oz.",
        )

    # 2. Validar stock de vasos de icopor y dulces de la receta en la sede
    recipes_df = pd.read_sql("SELECT supply_name, qty_per_drink FROM drink_recipes WHERE size_oz = ?", conn, params=(payload.size_oz,))
    for _, r in recipes_df.iterrows():
        sup = r["supply_name"]
        needed = int(math.ceil(r["qty_per_drink"] * payload.units_sold))
        sup_row = loc_stock[loc_stock["supply_name"] == sup]
        avail = int(sup_row["unidades_disponibles"].sum()) if not sup_row.empty else 0
        if needed > avail:
            conn.close()
            raise HTTPException(
                status_code=400,
                detail=f"No se puede vender en {payload.location_name}: inventario agotado de {sup}. Disponible: {avail} und, Requerido: {needed} und.",
            )

    dt_obj = datetime.strptime(payload.sale_date, "%Y-%m-%d")
    day_names = ["Lunes", "Martes", "Miercoles", "Jueves", "Viernes", "Sabado", "Domingo"]
    day_str = day_names[dt_obj.weekday()]
    addon_val = None if payload.addon_name in (None, "", "Ninguna") else payload.addon_name

    promo_f, add_rev, g_rev, cogs_v, net_p = calculate_sale_financials(
        payload.size_oz, payload.drink_type, payload.units_sold, dt_obj, addon_val
    )
    cur = conn.cursor()
    cur.execute(
        """INSERT INTO sales_transactions
           (sale_date, day_of_week, location_name, size_oz, drink_type, units_sold, is_promo_applied, addon_revenue_cop, gross_revenue_cop, cogs_cop, net_profit_cop)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            payload.sale_date,
            day_str,
            payload.location_name,
            payload.size_oz,
            payload.drink_type,
            payload.units_sold,
            promo_f,
            add_rev,
            g_rev,
            cogs_v,
            net_p,
        ),
    )
    conn.commit()
    conn.close()
    return {
        "status": "ok",
        "promo_applied": bool(promo_f),
        "gross_revenue_cop": g_rev,
        "cogs_cop": cogs_v,
        "net_profit_cop": net_p,
    }


@app.post("/api/waste")
def create_waste(payload: WasteCreate):
    conn = get_connection()
    final_var = get_supply_variant_label(payload.supply_name, payload.drink_variant)
    if payload.supply_name == "Liquido para granizados":
        unit_c = 200000 if final_var == "Con Licor" else 140000
    else:
        match = [s[5] for s in SUPPLIES_CATALOG if s[0] == payload.supply_name]
        if not match:
            conn.close()
            raise HTTPException(status_code=400, detail="Insumo no válido")
        unit_c = match[0]

    reason_text = payload.reason
    if payload.location_name == "Bodega Central":
        try:
            fefo_trace = consume_bodega_fefo(
                conn, payload.supply_name, final_var, float(payload.removed_purchase_qty)
            )
            reason_text = f"{payload.reason} [FEFO: {fefo_trace}]"
        except ValueError as exc:
            conn.close()
            raise HTTPException(status_code=400, detail=str(exc))
    else:
        _, points_df = compute_inventory_balances(conn)
        pt_row = points_df[
            (points_df["destination"] == payload.location_name)
            & (points_df["supply_name"] == payload.supply_name)
            & (points_df["drink_variant"] == final_var)
        ]
        avail_boxes = int(pt_row["cajas_enteras_disponibles"].sum()) if not pt_row.empty else 0
        if payload.removed_purchase_qty > avail_boxes:
            conn.close()
            raise HTTPException(
                status_code=400,
                detail=f"Saldo insuficiente en {payload.location_name} para dar de baja {payload.removed_purchase_qty} cajas/paq de {payload.supply_name}. Disponible: {avail_boxes}.",
            )

    total_loss = int(round(payload.removed_purchase_qty * unit_c))
    cur = conn.cursor()
    cur.execute(
        """INSERT INTO waste_shrinkage
           (waste_date, location_name, supply_name, drink_variant, removed_purchase_qty, unit_cost_cop, total_loss_cop, reason)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            payload.waste_date,
            payload.location_name,
            payload.supply_name,
            final_var,
            payload.removed_purchase_qty,
            unit_c,
            total_loss,
            reason_text,
        ),
    )
    conn.commit()
    conn.close()
    return {"status": "ok", "total_loss_cop": total_loss, "reason": reason_text}


@app.get("/api/export-excel")
def export_excel():
    conn = get_connection()
    bodega_df, points_df = compute_inventory_balances(conn)
    profit_df = pd.read_sql("SELECT * FROM vw_location_profitability", conn)
    invoices_df = pd.read_sql("SELECT * FROM purchase_invoices ORDER BY expiration_date ASC", conn)
    dispatches_df = pd.read_sql("SELECT * FROM dispatch_movements ORDER BY movement_id DESC", conn)
    waste_df = pd.read_sql("SELECT * FROM waste_shrinkage ORDER BY waste_date DESC", conn)
    conn.close()

    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        profit_df.to_excel(writer, sheet_name="Rentabilidad_Sedes", index=False)
        bodega_df.to_excel(writer, sheet_name="Stock_Bodega_Central", index=False)
        points_df.to_excel(writer, sheet_name="Stock_Puntos_Venta", index=False)
        invoices_df.to_excel(writer, sheet_name="Lotes_FEFO_Facturas", index=False)
        dispatches_df.to_excel(writer, sheet_name="Despachos_Trazabilidad", index=False)
        waste_df.to_excel(writer, sheet_name="Mermas_Vencimientos", index=False)
    output.seek(0)

    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=warehouse_dispatch_fefo_report.xlsx"},
    )


# ==================== FRONTEND WEB (CSS NATIVO AUTOCONTENIDO) ====================
@app.get("/", response_class=HTMLResponse)
def serve_frontend():
    return """<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Granizados ERP · Warehouse & FEFO Logistics</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
  <style>
    :root {
      --navy-950: #06111e;
      --navy-900: #09192b;
      --navy-800: #0f2942;
      --teal-600: #0d9488;
      --teal-700: #0f766e;
      --teal-100: #ccfbf1;
      --slate-50: #f8fafc;
      --slate-100: #f1f5f9;
      --slate-200: #e2e8f0;
      --slate-400: #94a3b8;
      --slate-500: #64748b;
      --slate-700: #334155;
      --slate-900: #0f172a;
      --rose-600: #e11d48;
    }

    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      background-color: var(--slate-100);
      color: var(--slate-900);
      display: flex;
      min-height: 100vh;
      line-height: 1.45;
    }

    .sidebar {
      width: 260px;
      background: linear-gradient(180deg, var(--navy-950) 0%, var(--navy-900) 100%);
      color: #fff;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      position: sticky;
      top: 0;
      height: 100vh;
      flex-shrink: 0;
      border-right: 1px solid rgba(255,255,255,0.08);
    }
    .brand-box {
      padding: 22px 20px;
      border-bottom: 1px solid rgba(255,255,255,0.08);
      display: flex;
      align-items: center;
      gap: 12px;
    }
    .brand-logo {
      width: 38px;
      height: 38px;
      border-radius: 10px;
      background: var(--teal-600);
      color: #fff;
      font-weight: 800;
      font-size: 18px;
      display: flex;
      align-items: center;
      justify-content: center;
      box-shadow: 0 4px 12px rgba(13, 148, 136, 0.35);
    }
    .brand-title { font-weight: 700; font-size: 15px; display: block; }
    .brand-sub { font-size: 11px; color: #5eead4; font-weight: 500; }

    .nav-group { padding: 14px 12px; }
    .nav-label {
      font-size: 10px;
      text-transform: uppercase;
      letter-spacing: 0.08em;
      color: var(--slate-400);
      font-weight: 700;
      padding: 10px 12px 6px;
    }
    .nav-btn {
      width: 100%;
      background: transparent;
      border: none;
      border-left: 3px solid transparent;
      color: #cbd5e1;
      text-align: left;
      padding: 10px 12px;
      border-radius: 0 8px 8px 0;
      font-size: 13px;
      font-weight: 500;
      cursor: pointer;
      display: flex;
      align-items: center;
      gap: 10px;
      transition: all 0.15s ease;
      margin-bottom: 3px;
    }
    .nav-btn:hover { background: rgba(255,255,255,0.06); color: #fff; }
    .nav-btn.active {
      background: rgba(13, 148, 136, 0.2);
      color: #5eead4;
      border-left-color: #14b8a6;
      font-weight: 600;
    }

    .sidebar-footer { padding: 16px; border-top: 1px solid rgba(255,255,255,0.08); }
    .status-pill {
      background: rgba(255,255,255,0.05);
      border-radius: 10px;
      padding: 10px 12px;
      font-size: 11px;
      margin-bottom: 10px;
      color: #cbd5e1;
    }
    .status-dot { color: #34d399; font-weight: 700; float: right; }
    .docs-link {
      display: block;
      text-align: center;
      background: rgba(255,255,255,0.1);
      color: #fff;
      text-decoration: none;
      font-size: 12px;
      font-weight: 600;
      padding: 9px;
      border-radius: 8px;
    }
    .docs-link:hover { background: rgba(255,255,255,0.18); }

    .main-shell { flex: 1; display: flex; flex-direction: column; min-width: 0; }
    .topbar {
      background: #fff;
      border-bottom: 1px solid var(--slate-200);
      padding: 14px 28px;
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      position: sticky;
      top: 0;
      z-index: 20;
    }
    .topbar h1 { font-size: 17px; font-weight: 700; color: var(--slate-900); }
    .topbar p { font-size: 12px; color: var(--slate-500); }
    .topbar-actions { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }

    select, input {
      font-family: inherit;
      font-size: 12px;
      padding: 8px 11px;
      border-radius: 8px;
      border: 1px solid #cbd5e1;
      background: #fff;
      color: var(--slate-900);
      outline: none;
    }
    select:focus, input:focus { border-color: var(--teal-600); box-shadow: 0 0 0 3px rgba(13,148,136,0.12); }

    .btn-export {
      background: var(--teal-600);
      color: #fff;
      text-decoration: none;
      font-size: 12px;
      font-weight: 600;
      padding: 9px 14px;
      border-radius: 8px;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      box-shadow: 0 2px 6px rgba(13,148,136,0.25);
    }
    .btn-export:hover { background: var(--teal-700); }

    .workspace { padding: 24px 28px; max-width: 1360px; width: 100%; margin: 0 auto; }

    .kpi-grid {
      display: grid;
      grid-template-columns: repeat(5, 1fr);
      gap: 16px;
      margin-bottom: 22px;
    }
    .card {
      background: #fff;
      border: 1px solid var(--slate-200);
      border-radius: 12px;
      padding: 18px;
      box-shadow: 0 1px 3px rgba(15, 23, 42, 0.04);
    }
    .kpi-card.highlight {
      border-color: #5eead4;
      background: linear-gradient(135deg, #ffffff 0%, #f0fdfa 100%);
    }
    .kpi-label { font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.04em; color: var(--slate-500); }
    .kpi-value { font-size: 21px; font-weight: 800; margin: 6px 0 4px; color: var(--slate-900); }
    .kpi-value.teal { color: var(--teal-700); }
    .kpi-value.rose { color: var(--rose-600); }
    .kpi-value.sky { color: #0369a1; }
    .kpi-sub { font-size: 11px; color: var(--slate-400); }
    .badge-margin {
      float: right;
      background: var(--teal-100);
      color: var(--teal-700);
      font-size: 10px;
      font-weight: 700;
      padding: 2px 8px;
      border-radius: 99px;
    }

    .grid-2-1 { display: grid; grid-template-columns: 2fr 1fr; gap: 20px; margin-bottom: 22px; }
    .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; margin-bottom: 22px; }
    .grid-1-2 { display: grid; grid-template-columns: 1fr 2fr; gap: 20px; margin-bottom: 22px; }

    .section-title { font-size: 14px; font-weight: 700; color: var(--slate-900); margin-bottom: 4px; }
    .section-sub { font-size: 12px; color: var(--slate-500); margin-bottom: 14px; }

    .alerts-list { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; max-height: 190px; overflow-y: auto; }
    .alert-item {
      padding: 10px 12px;
      border-radius: 8px;
      font-size: 12px;
      border: 1px solid;
      display: flex;
      gap: 8px;
      align-items: flex-start;
    }
    .alert-danger { background: #fff1f2; border-color: #fecdd3; color: #9f1239; }
    .alert-warning { background: #fffbeb; border-color: #fde68a; color: #92400e; }

    .quota-row { margin-bottom: 14px; }
    .quota-header { display: flex; justify-content: space-between; font-size: 12px; font-weight: 600; margin-bottom: 5px; }
    .progress-track { width: 100%; height: 8px; background: var(--slate-100); border-radius: 99px; overflow: hidden; }
    .progress-fill { height: 100%; background: var(--teal-600); border-radius: 99px; }

    .form-grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 10px; }
    .form-group { margin-bottom: 10px; }
    .form-group label { display: block; font-size: 11px; font-weight: 600; color: var(--slate-500); margin-bottom: 4px; }
    .form-group input, .form-group select { width: 100%; }

    .btn-primary {
      width: 100%;
      padding: 10px;
      border: none;
      border-radius: 8px;
      font-size: 12px;
      font-weight: 700;
      color: #fff;
      cursor: pointer;
      margin-top: 4px;
    }
    .btn-navy { background: var(--navy-800); }
    .btn-navy:hover { background: var(--navy-950); }
    .btn-teal { background: var(--teal-600); }
    .btn-teal:hover { background: var(--teal-700); }
    .btn-rose { background: var(--rose-600); }
    .btn-rose:hover { background: #be123c; }

    .table-wrap { overflow-x: auto; }
    table { width: 100%; border-collapse: collapse; font-size: 12px; text-align: left; }
    th {
      background: var(--slate-50);
      color: var(--slate-500);
      font-size: 11px;
      text-transform: uppercase;
      padding: 10px;
      border-bottom: 1px solid var(--slate-200);
    }
    td { padding: 10px; border-bottom: 1px solid var(--slate-100); }
    tr:hover td { background: var(--slate-50); }
    .text-right { text-align: right; }
    .pill {
      display: inline-block;
      padding: 2px 8px;
      border-radius: 99px;
      font-size: 10px;
      font-weight: 700;
      background: var(--slate-100);
      color: var(--slate-700);
    }

    .hidden { display: none !important; }
    .mobile-select { display: none; }
    #toast {
      position: fixed;
      bottom: 20px;
      right: 20px;
      z-index: 99;
      padding: 12px 16px;
      border-radius: 10px;
      font-size: 12px;
      font-weight: 600;
      box-shadow: 0 10px 25px rgba(0,0,0,0.2);
      background: var(--navy-950);
      color: #5eead4;
      border: 1px solid var(--teal-600);
    }
    #toast.error { background: #4c0519; color: #ffe4e6; border-color: #f43f5e; }

    @media (max-width: 1024px) {
      .kpi-grid { grid-template-columns: repeat(2, 1fr); }
      .grid-2-1, .grid-2, .grid-1-2 { grid-template-columns: 1fr; }
    }
    @media (max-width: 768px) {
      .sidebar { display: none; }
      .mobile-select { display: inline-block; }
      .alerts-list { grid-template-columns: 1fr; }
    }
  </style>
</head>
<body>

  <div id="toast" class="hidden"></div>

  <!-- Sidebar -->
  <aside class="sidebar">
    <div>
      <div class="brand-box">
        <div class="brand-logo">G</div>
        <div>
          <span class="brand-title">Granizados ERP</span>
          <span class="brand-sub">Logística & FEFO BI</span>
        </div>
      </div>

      <div class="nav-group">
        <div class="nav-label">Analítica</div>
        <button onclick="switchView('overview', this)" class="nav-btn active">📊 Resumen Ejecutivo</button>
        <button onclick="switchView('inventory', this)" class="nav-btn">📦 Inventario & FEFO</button>

        <div class="nav-label">Operaciones</div>
        <button onclick="switchView('pos', this)" class="nav-btn">🍹 Punto de Venta (L-M-X)</button>
        <button onclick="switchView('warehouse', this)" class="nav-btn">🚚 Bodega & Despachos</button>
        <button onclick="switchView('waste', this)" class="nav-btn">⚠️ Mermas & Bajas</button>
      </div>
    </div>

    <div class="sidebar-footer">
      <div class="status-pill">
        <span>Motor SQLite</span>
        <span class="status-dot">● Online</span>
        <div style="margin-top:4px; color:#94a3b8;">3 Sedes · Stock Exacto Positivo</div>
      </div>
      <a href="/docs" target="_blank" class="docs-link">Explorar API REST (/docs)</a>
    </div>
  </aside>

  <!-- Main Content -->
  <div class="main-shell">
    <header class="topbar">
      <div>
        <h1 id="pageTitle">Resumen Ejecutivo & Rentabilidad</h1>
        <p>Operación Centralizada · Cabecera, Cañaveral y Cuadra Play</p>
      </div>

      <div class="topbar-actions">
        <select class="mobile-select" onchange="switchView(this.value)">
          <option value="overview">📊 Resumen</option>
          <option value="inventory">📦 Inventario FEFO</option>
          <option value="pos">🍹 Ventas POS</option>
          <option value="warehouse">🚚 Bodega y Facturas</option>
          <option value="waste">⚠️ Mermas</option>
        </select>

        <select id="locFilter" onchange="loadDashboard()">
          <option value="ALL">Todas las Sedes (Consolidado)</option>
          <option value="Cabecera">Cabecera (110 cajas/mes)</option>
          <option value="Cañaveral">Cañaveral (109 cajas/mes)</option>
          <option value="Cuadra Play">Cuadra Play (111 cajas/mes)</option>
        </select>

        <a href="/api/export-excel" class="btn-export">📥 Exportar Excel (.xlsx)</a>
      </div>
    </header>

    <main class="workspace">
      <!-- KPI Cards -->
      <section class="kpi-grid">
        <div class="card kpi-card">
          <div class="kpi-label">Ingresos Brutos</div>
          <div id="kpiRev" class="kpi-value">$0</div>
          <div class="kpi-sub">Facturación acumulada</div>
        </div>
        <div class="card kpi-card">
          <div class="kpi-label">Costo Insumos (COGS)</div>
          <div id="kpiCogs" class="kpi-value">$0</div>
          <div class="kpi-sub">Líquido + Dulces + Vasos Icopor</div>
        </div>
        <div class="card kpi-card">
          <div class="kpi-label">Pérdidas Mermas</div>
          <div id="kpiWaste" class="kpi-value rose">$0</div>
          <div class="kpi-sub">Vencimientos y daños</div>
        </div>
        <div class="card kpi-card highlight">
          <div>
            <span class="kpi-label" style="color:#0f766e;">Utilidad Neta Real</span>
            <span id="kpiMarginBadge" class="badge-margin">0%</span>
          </div>
          <div id="kpiNet" class="kpi-value teal">$0</div>
          <div class="kpi-sub" style="color:#0d9488;">Post-mermas y promos</div>
        </div>
        <div class="card kpi-card">
          <div class="kpi-label">Vasos Vendidos</div>
          <div id="kpiDrinks" class="kpi-value sky">0</div>
          <div class="kpi-sub">Unidades (8oz a 32oz)</div>
        </div>
      </section>

      <!-- VIEW 1: OVERVIEW -->
      <div id="view-overview">
        <div class="grid-2-1">
          <div class="card">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px;">
              <h2 class="section-title" style="margin:0;">🚨 Alertas Operativas (Stock Crítico & Lotes FEFO)</h2>
              <span id="alertCounter" class="pill">0 activas</span>
            </div>
            <div id="alertsBox" class="alerts-list"></div>
          </div>

          <div class="card">
            <h2 class="section-title">Cupos Mensuales por Sede</h2>
            <p class="section-sub">Consumo proyectado de líquido</p>
            <div id="quotasBox"></div>
            <div style="font-size:11px; color:#64748b; border-top:1px solid #e2e8f0; padding-top:10px; margin-top:10px;">
              1 caja (4×6L) = 892.69 oz servidas (+10% expansión).
            </div>
          </div>
        </div>

        <div class="grid-2">
          <div class="card">
            <h3 class="section-title">Ingresos vs Utilidad Neta por Sede (COP)</h3>
            <p class="section-sub">Comparativa financiera consolidada</p>
            <canvas id="chartLocations" height="150"></canvas>
          </div>
          <div class="card">
            <h3 class="section-title">Utilidad Neta por Tamaño y Variante</h3>
            <p class="section-sub">Con Licor (incluye Promo 2x L-M-X) vs Sin Licor</p>
            <canvas id="chartSizes" height="150"></canvas>
          </div>
        </div>
      </div>

      <!-- VIEW 2: INVENTORY -->
      <div id="view-inventory" class="hidden">
        <div class="grid-2">
          <div class="card">
            <h3 class="section-title">Saldos Exactos en Bodega Central (FEFO)</h3>
            <p class="section-sub">Cajas/paquetes cerrados y total de unidades disponibles</p>
            <div class="table-wrap">
              <table>
                <thead>
                  <tr><th>Insumo</th><th>Categoría</th><th class="text-right">Cajas/Paq</th><th class="text-right">Unidades Exactas</th></tr>
                </thead>
                <tbody id="bodegaTable"></tbody>
              </table>
            </div>
          </div>

          <div class="card">
            <h3 class="section-title">Inventario Exacto en Puntos de Venta</h3>
            <p class="section-sub">Unidades y cajas cerradas disponibles tras descontar ventas BOM</p>
            <div class="table-wrap">
              <table>
                <thead>
                  <tr><th>Sede</th><th>Insumo</th><th>Categoría</th><th class="text-right">Cajas/Paq</th><th class="text-right">Unidades Exactas</th></tr>
                </thead>
                <tbody id="pointsTable"></tbody>
              </table>
            </div>
          </div>
        </div>

        <div class="card">
          <h3 class="section-title">Bitácora de Despachos & Trazabilidad FEFO</h3>
          <p class="section-sub">Historial de lotes descontados por fecha de vencimiento más próxima</p>
          <div class="table-wrap">
            <table>
              <thead>
                <tr><th>Fecha</th><th>Destino</th><th>Insumo</th><th class="text-right">Cajas/Paq</th><th>Lotes FEFO Descontados</th></tr>
              </thead>
              <tbody id="dispatchTable"></tbody>
            </table>
          </div>
        </div>
      </div>

      <!-- VIEW 3: POS -->
      <div id="view-pos" class="hidden">
        <div class="grid-1-2">
          <div class="card">
            <h3 class="section-title" style="color:#0f766e;">Registrar Venta en Punto</h3>
            <p class="section-sub">Valida stock en sede, aplica promo 2x L-M-X y descuenta BOM</p>
            <div class="form-grid-2">
              <div class="form-group"><label>Fecha</label><input id="saleDate" type="date" value="2026-12-15" /></div>
              <div class="form-group"><label>Sede</label><select id="saleLoc"><option>Cabecera</option><option>Cañaveral</option><option>Cuadra Play</option></select></div>
            </div>
            <div class="form-grid-2">
              <div class="form-group"><label>Tamaño</label><select id="saleSize"><option>8oz</option><option>12oz</option><option selected>16oz</option><option>20oz</option><option>24oz</option><option>32oz</option></select></div>
              <div class="form-group"><label>Variante</label><select id="saleType"><option>Con Licor</option><option>Sin Licor</option></select></div>
            </div>
            <div class="form-grid-2">
              <div class="form-group"><label>Vasos</label><input id="saleUnits" type="number" value="2" min="1" step="1" /></div>
              <div class="form-group"><label>Adición Extra</label><select id="saleAddon"><option value="">Ninguna</option><option>3 Gomas Extra</option><option>1 Candy Extra</option><option>1 Bandera Extra</option><option>1 Sandia Extra</option><option>1 Bombon Extra</option><option>1 Cucharada Perlas Extra</option></select></div>
            </div>
            <button onclick="submitSale()" class="btn-primary btn-teal">Confirmar Venta</button>
          </div>

          <div class="card">
            <h3 class="section-title">Tarifario Oficial & Recetas BOM</h3>
            <p class="section-sub">Promoción 2x válida Lunes, Martes y Miércoles en presentación Con Licor</p>
            <div class="table-wrap">
              <table>
                <thead>
                  <tr><th>Tamaño</th><th>Con Licor</th><th style="color:#0f766e;">Promo 2x L-M-X</th><th>Sin Licor</th><th>Insumos BOM Incluidos</th></tr>
                </thead>
                <tbody>
                  <tr><td><b>8 oz</b></td><td>$8.000</td><td style="color:#0f766e;font-weight:700;">$12.000</td><td>$6.000</td><td>Vaso Icopor 8oz + 1 cda Xballs, 2 Gomas, 1 Bombón</td></tr>
                  <tr><td><b>12 oz</b></td><td>$12.000</td><td style="color:#0f766e;font-weight:700;">$18.000</td><td>$9.000</td><td>Vaso Icopor 12oz + 1 cda Xballs, 3 Gomas, 1 Bombón</td></tr>
                  <tr><td><b>16 oz</b></td><td>$16.000</td><td style="color:#0f766e;font-weight:700;">$24.000</td><td>$12.000</td><td>Vaso Icopor 16oz + 1 cda Xballs, 4 Gomas, 1 Candy</td></tr>
                  <tr><td><b>20 oz</b></td><td>$20.000</td><td style="color:#0f766e;font-weight:700;">$30.000</td><td>$15.000</td><td>Vaso Icopor 20oz + 1.5 cda Xballs, 4 Gomas, 1 Candy, 1 Bandera</td></tr>
                  <tr><td><b>24 oz</b></td><td>$24.000</td><td style="color:#0f766e;font-weight:700;">$36.000</td><td>$18.000</td><td>Vaso Icopor 24oz + 2 cda Xballs, 5 Gomas, 1 Candy, 1 Bandera, 1 Sandía</td></tr>
                  <tr><td><b>32 oz</b></td><td>$32.000</td><td style="color:#0f766e;font-weight:700;">$48.000</td><td>$24.000</td><td>Vaso Icopor 32oz + 2 cda Xballs, 5 Gomas, 1 Candy, 1 Bandera, 1 Sandía</td></tr>
                </tbody>
              </table>
            </div>
          </div>
        </div>
      </div>

      <!-- VIEW 4: WAREHOUSE -->
      <div id="view-warehouse" class="hidden">
        <div class="grid-2">
          <div class="card">
            <h3 class="section-title">Ingreso Manual de Factura (Entrada Bodega)</h3>
            <p class="section-sub">Sin Licor aplica 30% menos · Vasos de icopor ingresan por caja (500, 1.000 o 2.000 und)</p>
            <div class="form-group"><label>N° Factura</label><input id="invNum" type="text" placeholder="Ej. FAC-3050" /></div>
            <div class="form-grid-2">
              <div class="form-group"><label>Fecha</label><input id="invDate" type="date" value="2026-12-15" /></div>
              <div class="form-group"><label>Sede Financiadora</label><select id="invBuyer"><option>Cabecera</option><option>Cañaveral</option><option>Cuadra Play</option></select></div>
            </div>
            <div class="form-group"><label>Insumo</label>
              <select id="invSupply" onchange="syncVariant('invSupply', 'invVar')">
                <option>Liquido para granizados</option>
                <option>Gomas</option><option>Xballs</option><option>Candys</option><option>Banderas</option><option>Sandias</option><option>Bombones</option>
                <option>Vaso Icopor 8oz</option><option>Vaso Icopor 12oz</option><option>Vaso Icopor 16oz</option>
                <option>Vaso Icopor 20oz</option><option>Vaso Icopor 24oz</option><option>Vaso Icopor 32oz</option>
              </select>
            </div>
            <div class="form-grid-2">
              <div class="form-group"><label>Categoría / Variante</label><select id="invVar"><option>Con Licor</option><option>Sin Licor</option><option>Dulces</option><option>Vasos</option></select></div>
              <div class="form-group"><label>Cajas / Paquetes (Exacto)</label><input id="invQty" type="number" value="5" min="1" step="1" /></div>
            </div>
            <div class="form-grid-2">
              <div class="form-group"><label>Costo Bolsa Licor ($40k–$60k)</label><input id="invBagCost" type="number" value="50000" min="40000" max="60000" step="1000" /></div>
              <div class="form-group"><label>Vencimiento Lote</label><input id="invExp" type="date" value="2027-02-15" /></div>
            </div>
            <button onclick="submitInvoice()" class="btn-primary btn-navy">Guardar Factura en Bodega Central</button>
          </div>

          <div class="card">
            <h3 class="section-title">Despacho FEFO hacia Punto de Venta</h3>
            <p class="section-sub">Descuenta cajas/paquetes completos de los lotes más próximos a vencer</p>
            <div class="form-grid-2">
              <div class="form-group"><label>Fecha Despacho</label><input id="dispDate" type="date" value="2026-12-15" /></div>
              <div class="form-group"><label>Punto Destino</label><select id="dispDest"><option>Cabecera</option><option>Cañaveral</option><option>Cuadra Play</option></select></div>
            </div>
            <div class="form-group"><label>Insumo</label>
              <select id="dispSup" onchange="syncVariant('dispSup', 'dispVar')">
                <option>Liquido para granizados</option>
                <option>Gomas</option><option>Xballs</option><option>Candys</option><option>Banderas</option><option>Sandias</option><option>Bombones</option>
                <option>Vaso Icopor 8oz</option><option>Vaso Icopor 12oz</option><option>Vaso Icopor 16oz</option>
                <option>Vaso Icopor 20oz</option><option>Vaso Icopor 24oz</option><option>Vaso Icopor 32oz</option>
              </select>
            </div>
            <div class="form-grid-2">
              <div class="form-group"><label>Categoría / Variante</label><select id="dispVar"><option>Con Licor</option><option>Sin Licor</option><option>Dulces</option><option>Vasos</option></select></div>
              <div class="form-group"><label>Cajas / Paquetes a Enviar</label><input id="dispQty" type="number" value="2" min="1" step="1" /></div>
            </div>
            <button onclick="submitDispatch()" class="btn-primary btn-navy">Ejecutar Despacho FEFO</button>
          </div>
        </div>
      </div>

      <!-- VIEW 5: WASTE -->
      <div id="view-waste" class="hidden">
        <div class="grid-1-2">
          <div class="card">
            <h3 class="section-title" style="color:#e11d48;">Registrar Baja por Vencimiento o Daño</h3>
            <p class="section-sub">Descuenta cajas/paquetes enteros y resta el costo de la utilidad</p>
            <div class="form-grid-2">
              <div class="form-group"><label>Fecha</label><input id="wasteDate" type="date" value="2026-12-15" /></div>
              <div class="form-group"><label>Ubicación</label><select id="wasteLoc"><option>Bodega Central</option><option>Cabecera</option><option>Cañaveral</option><option>Cuadra Play</option></select></div>
            </div>
            <div class="form-group"><label>Insumo</label>
              <select id="wasteSup" onchange="syncVariant('wasteSup', 'wasteVar')">
                <option>Liquido para granizados</option>
                <option>Gomas</option><option>Xballs</option><option>Candys</option><option>Banderas</option><option>Sandias</option><option>Bombones</option>
                <option>Vaso Icopor 8oz</option><option>Vaso Icopor 12oz</option><option>Vaso Icopor 16oz</option>
                <option>Vaso Icopor 20oz</option><option>Vaso Icopor 24oz</option><option>Vaso Icopor 32oz</option>
              </select>
            </div>
            <div class="form-grid-2">
              <div class="form-group"><label>Categoría / Variante</label><select id="wasteVar"><option>Con Licor</option><option>Sin Licor</option><option>Dulces</option><option>Vasos</option></select></div>
              <div class="form-group"><label>Cajas / Paquetes (Exacto)</label><input id="wasteQty" type="number" value="1" step="1" min="1" /></div>
            </div>
            <div class="form-group"><label>Motivo</label><select id="wasteReason"><option>Vencimiento</option><option>Daño en Bodega</option><option>Daño en Punto</option></select></div>
            <button onclick="submitWaste()" class="btn-primary btn-rose">Confirmar Baja de Inventario</button>
          </div>

          <div class="card">
            <h3 class="section-title">Historial de Mermas & Pérdidas Contabilizadas</h3>
            <p class="section-sub">Registro auditado de retiros en bodega y sedes</p>
            <div class="table-wrap">
              <table>
                <thead>
                  <tr><th>Fecha</th><th>Ubicación</th><th>Insumo</th><th class="text-right">Cajas/Paq</th><th class="text-right">Pérdida</th><th>Motivo</th></tr>
                </thead>
                <tbody id="wasteTable"></tbody>
              </table>
            </div>
          </div>
        </div>
      </div>
    </main>
  </div>

  <script>
    let locChart, sizeChart;
    const fmtCOP = (n) => '$' + Math.round(n).toLocaleString('es-CO');
    const fmtInt = (n) => Math.round(n).toLocaleString('es-CO');

    const titles = {
      overview: 'Resumen Ejecutivo & Rentabilidad',
      inventory: 'Inventario Exacto & Trazabilidad FEFO',
      pos: 'Punto de Venta & Promociones L-M-X',
      warehouse: 'Bodega Central, Facturas & Despachos',
      waste: 'Control de Mermas & Vencimientos'
    };

    function syncVariant(supplySelectId, variantSelectId) {
      const sup = document.getElementById(supplySelectId).value;
      const varEl = document.getElementById(variantSelectId);
      if (sup === 'Liquido para granizados') {
        if (varEl.value !== 'Con Licor' && varEl.value !== 'Sin Licor') {
          varEl.value = 'Con Licor';
        }
      } else if (sup.startsWith('Vaso Icopor')) {
        varEl.value = 'Vasos';
      } else {
        varEl.value = 'Dulces';
      }
    }

    function switchView(viewName, btnEl = null) {
      ['overview', 'inventory', 'pos', 'warehouse', 'waste'].forEach(v => {
        document.getElementById('view-' + v).classList.add('hidden');
      });
      document.getElementById('view-' + viewName).classList.remove('hidden');
      document.getElementById('pageTitle').innerText = titles[viewName] || 'Dashboard';

      if (btnEl) {
        document.querySelectorAll('.nav-btn').forEach(b => b.classList.remove('active'));
        btnEl.classList.add('active');
      }
    }

    function showToast(msg, isError = false) {
      const t = document.getElementById('toast');
      t.className = isError ? 'error' : '';
      t.innerText = (isError ? '⚠️ ' : '✅ ') + msg;
      t.classList.remove('hidden');
      setTimeout(() => t.classList.add('hidden'), 4500);
    }

    async function loadDashboard() {
      const loc = document.getElementById('locFilter').value;
      const res = await fetch(`/api/dashboard?location=${encodeURIComponent(loc)}&_t=${Date.now()}`, {
        cache: 'no-store'
      });
      const data = await res.json();

      document.getElementById('kpiRev').innerText = fmtCOP(data.kpis.total_revenue_cop);
      document.getElementById('kpiCogs').innerText = fmtCOP(data.kpis.total_cogs_cop);
      document.getElementById('kpiWaste').innerText = fmtCOP(data.kpis.waste_loss_cop);
      document.getElementById('kpiNet').innerText = fmtCOP(data.kpis.net_profit_cop);
      document.getElementById('kpiDrinks').innerText = fmtInt(data.kpis.total_drinks);

      const marginPct = data.kpis.total_revenue_cop > 0
        ? ((data.kpis.net_profit_cop / data.kpis.total_revenue_cop) * 100).toFixed(1)
        : '0.0';
      document.getElementById('kpiMarginBadge').innerText = `${marginPct}% margen`;

      document.getElementById('alertCounter').innerText = `${data.alerts.length} activas`;
      const alertsBox = document.getElementById('alertsBox');
      alertsBox.innerHTML = data.alerts.length === 0
        ? '<div class="alert-item" style="background:#ecfdf5;border-color:#a7f3d0;color:#065f46;grid-column:span 2;">✅ Todo en orden: stock positivo y fechas de vencimiento dentro de parámetros.</div>'
        : data.alerts.map(a => `
            <div class="alert-item ${a.level === 'danger' ? 'alert-danger' : 'alert-warning'}">
              <span>${a.level === 'danger' ? '🔴' : '🟡'}</span>
              <span>${a.message}</span>
            </div>
          `).join('');

      document.getElementById('quotasBox').innerHTML = data.profit_by_location.map(l => {
        const pct = Math.min(100, Math.round((l.total_drinks_sold / (l.monthly_box_quota * 110)) * 100));
        return `
          <div class="quota-row">
            <div class="quota-header">
              <span>${l.location_name}</span>
              <span style="color:#0f766e;">${l.monthly_box_quota} cajas/mes</span>
            </div>
            <div class="progress-track"><div class="progress-fill" style="width:${pct}%"></div></div>
          </div>
        `;
      }).join('');

      document.getElementById('bodegaTable').innerHTML = data.bodega_stock.map(r => `
        <tr>
          <td><b>${r.supply_name}</b></td>
          <td><span class="pill">${r.drink_variant}</span></td>
          <td class="text-right" style="font-weight:700;color:${r.cajas_cerradas_bodega <= r.min_stock_alert ? '#e11d48' : '#0f766e'};">${fmtInt(r.cajas_cerradas_bodega)}</td>
          <td class="text-right" style="color:#334155;">${fmtInt(r.unidades_exactas_bodega)} ${r.consumption_unit}</td>
        </tr>
      `).join('');

      document.getElementById('pointsTable').innerHTML = data.points_stock.map(p => `
        <tr>
          <td><b>${p.destination}</b></td>
          <td>${p.supply_name}</td>
          <td><span class="pill">${p.drink_variant}</span></td>
          <td class="text-right" style="font-weight:700;color:${p.cajas_enteras_disponibles <= 2 ? '#d97706' : '#0f766e'};">${fmtInt(p.cajas_enteras_disponibles)}</td>
          <td class="text-right" style="color:#334155;">${fmtInt(p.unidades_disponibles)} ${p.consumption_unit}</td>
        </tr>
      `).join('');

      document.getElementById('dispatchTable').innerHTML = data.recent_dispatches.map(d => `
        <tr>
          <td>${d.movement_date}</td>
          <td><b>${d.destination}</b></td>
          <td>${d.supply_name} (${d.drink_variant})</td>
          <td class="text-right"><b>${fmtInt(d.dispatched_purchase_qty)}</b></td>
          <td style="color:#64748b;font-size:11px;">${d.source_invoices_trace || '-'}</td>
        </tr>
      `).join('');

      document.getElementById('wasteTable').innerHTML = data.recent_waste.map(w => `
        <tr>
          <td>${w.waste_date}</td>
          <td><b>${w.location_name}</b></td>
          <td>${w.supply_name} (${w.drink_variant})</td>
          <td class="text-right">${fmtInt(w.removed_purchase_qty)}</td>
          <td class="text-right" style="font-weight:700;color:#e11d48;">${fmtCOP(w.total_loss_cop)}</td>
          <td style="color:#64748b;font-size:11px;">${w.reason}</td>
        </tr>
      `).join('');

      if (typeof Chart !== 'undefined') {
        if (locChart) locChart.destroy();
        locChart = new Chart(document.getElementById('chartLocations'), {
          type: 'bar',
          data: {
            labels: data.profit_by_location.map(x => x.location_name),
            datasets: [
              { label: 'Ingresos Brutos', data: data.profit_by_location.map(x => x.total_revenue_cop), backgroundColor: '#0f2942', borderRadius: 6 },
              { label: 'Utilidad Neta Real', data: data.profit_by_location.map(x => x.net_profit_after_waste_cop), backgroundColor: '#0d9488', borderRadius: 6 }
            ]
          },
          options: { responsive: true, plugins: { legend: { position: 'bottom' } } }
        });

        const sizes = ['8oz', '12oz', '16oz', '20oz', '24oz', '32oz'];
        const licorData = sizes.map(s => (data.profit_by_size.find(x => x.size_oz === s && x.drink_type === 'Con Licor') || {}).net_profit_cop || 0);
        const sinData = sizes.map(s => (data.profit_by_size.find(x => x.size_oz === s && x.drink_type === 'Sin Licor') || {}).net_profit_cop || 0);

        if (sizeChart) sizeChart.destroy();
        sizeChart = new Chart(document.getElementById('chartSizes'), {
          type: 'bar',
          data: {
            labels: sizes,
            datasets: [
              { label: 'Con Licor', data: licorData, backgroundColor: '#163b5e', borderRadius: 6 },
              { label: 'Sin Licor', data: sinData, backgroundColor: '#38bdf8', borderRadius: 6 }
            ]
          },
          options: { responsive: true, plugins: { legend: { position: 'bottom' } } }
        });
      }
    }

    async function handleApiResponse(res, successFormatter) {
      const out = await res.json();
      if (!res.ok) {
        showToast(out.detail || 'Operación rechazada por validación de inventario', true);
        return;
      }
      showToast(successFormatter(out), false);
      await loadDashboard();
    }

    async function submitInvoice() {
      const qty = parseInt(document.getElementById('invQty').value);
      const bagCost = parseInt(document.getElementById('invBagCost').value);
      if (!qty || qty < 1) {
        showToast('Ingresa una cantidad entera mayor o igual a 1', true);
        return;
      }
      const payload = {
        invoice_number: document.getElementById('invNum').value || 'FAC-' + Date.now().toString().slice(-5),
        invoice_date: document.getElementById('invDate').value || '2026-12-15',
        buyer_location: document.getElementById('invBuyer').value,
        supply_name: document.getElementById('invSupply').value,
        drink_variant: document.getElementById('invVar').value,
        purchase_qty: qty,
        bag_cost_licor: bagCost || 50000,
        expiration_date: document.getElementById('invExp').value || '2027-02-15'
      };
      const res = await fetch('/api/invoices', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload) });
      await handleApiResponse(res, out => `Factura registrada (${out.variant}) por ${fmtCOP(out.total_cost_cop)} COP`);
    }

    async function submitSale() {
      const units = parseInt(document.getElementById('saleUnits').value);
      if (!units || units < 1) {
        showToast('Ingresa una cantidad válida de vasos', true);
        return;
      }
      const payload = {
        sale_date: document.getElementById('saleDate').value || '2026-12-15',
        location_name: document.getElementById('saleLoc').value,
        size_oz: document.getElementById('saleSize').value,
        drink_type: document.getElementById('saleType').value,
        units_sold: units,
        addon_name: document.getElementById('saleAddon').value
      };
      const res = await fetch('/api/sales', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload) });
      await handleApiResponse(res, out => `Venta registrada${out.promo_applied ? ' (Promo 2x L-M-X)' : ''} · Utilidad neta: ${fmtCOP(out.net_profit_cop)} COP`);
    }

    async function submitDispatch() {
      const qty = parseInt(document.getElementById('dispQty').value);
      if (!qty || qty < 1) {
        showToast('Ingresa una cantidad entera mayor o igual a 1', true);
        return;
      }
      const payload = {
        movement_date: document.getElementById('dispDate').value || '2026-12-15',
        destination: document.getElementById('dispDest').value,
        supply_name: document.getElementById('dispSup').value,
        drink_variant: document.getElementById('dispVar').value,
        dispatched_purchase_qty: qty
      };
      const res = await fetch('/api/dispatches', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload) });
      await handleApiResponse(res, out => `Despacho FEFO completado (${out.fefo_trace})`);
    }

    async function submitWaste() {
      const qty = parseInt(document.getElementById('wasteQty').value);
      if (!qty || qty < 1) {
        showToast('Ingresa una cantidad entera mayor o igual a 1', true);
        return;
      }
      const payload = {
        waste_date: document.getElementById('wasteDate').value || '2026-12-15',
        location_name: document.getElementById('wasteLoc').value,
        supply_name: document.getElementById('wasteSup').value,
        drink_variant: document.getElementById('wasteVar').value,
        removed_purchase_qty: qty,
        reason: document.getElementById('wasteReason').value
      };
      const res = await fetch('/api/waste', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload) });
      await handleApiResponse(res, out => `Baja registrada · Pérdida: ${fmtCOP(out.total_loss_cop)} COP`);
    }

    syncVariant('invSupply', 'invVar');
    syncVariant('dispSup', 'dispVar');
    syncVariant('wasteSup', 'wasteVar');
    loadDashboard();
  </script>
</body>
</html>
"""
