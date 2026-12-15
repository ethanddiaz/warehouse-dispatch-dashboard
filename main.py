import io
import os
import sqlite3
from datetime import datetime
from typing import Optional

import pandas as pd
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field

from src.init_database import (
    DB_PATH,
    SERVED_OZ_PER_BOX,
    SUPPLIES_CATALOG,
    calculate_sale_financials,
    consume_bodega_fefo,
    initialize_database,
)

app = FastAPI(
    title="Warehouse Operations, FEFO Dispatch & Granizados API",
    description="API REST y Dashboard Operativo para Bodega Central y Sedes (Cabecera, Cañaveral, Cuadra Play)",
    version="2.0.0",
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
        .merge(supplies[["supply_name", "purchase_unit", "min_stock_alert"]], on="supply_name", how="left")
        .fillna({"dispatched_qty": 0.0, "wasted_qty": 0.0})
    )
    bodega_df["stock_actual_bodega"] = bodega_df["stock_actual_bodega"].round(2)

    # Consumo por ventas en cada punto
    sales_vol = sales.merge(pricing, on=["size_oz", "drink_type"], how="left")
    sales_vol["oz_consumed"] = sales_vol["units_sold"] * sales_vol["size_volume_oz"]
    liq_consumed = (
        sales_vol.groupby(["location_name", "drink_type"], as_index=False)["oz_consumed"]
        .sum()
        .rename(columns={"location_name": "destination", "drink_type": "drink_variant"})
    )
    liq_consumed["supply_name"] = "Liquido para granizados"
    liq_consumed["consumed_pkg"] = liq_consumed["oz_consumed"] / SERVED_OZ_PER_BOX

    top_sales = sales.merge(recipes, on="size_oz", how="inner")
    top_sales["units_consumed"] = top_sales["units_sold"] * top_sales["qty_per_drink"]
    top_consumed = (
        top_sales.groupby(["location_name", "supply_name"], as_index=False)["units_consumed"]
        .sum()
        .rename(columns={"location_name": "destination"})
    )
    top_consumed = top_consumed.merge(supplies[["supply_name", "yield_per_purchase_unit"]], on="supply_name", how="left")
    top_consumed["drink_variant"] = "N/A"
    top_consumed["consumed_pkg"] = top_consumed["units_consumed"] / top_consumed["yield_per_purchase_unit"]

    all_consumed = pd.concat(
        [
            liq_consumed[["destination", "supply_name", "drink_variant", "consumed_pkg"]],
            top_consumed[["destination", "supply_name", "drink_variant", "consumed_pkg"]],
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
        .merge(supplies[["supply_name", "purchase_unit", "min_stock_alert"]], on="supply_name", how="left")
        .fillna({"consumed_pkg": 0.0, "wasted_pkg": 0.0})
    )
    points_df["stock_actual_punto"] = (
        points_df["dispatched_purchase_qty"] - points_df["consumed_pkg"] - points_df["wasted_pkg"]
    ).round(2)

    return bodega_df, points_df


# ==================== MODELOS PYDANTIC ====================
class InvoiceCreate(BaseModel):
    invoice_number: str
    invoice_date: str
    buyer_location: str
    supply_name: str
    drink_variant: str = "N/A"
    purchase_qty: float = Field(..., gt=0)
    bag_cost_licor: int = Field(default=50000, ge=40000, le=60000)
    expiration_date: str


class DispatchCreate(BaseModel):
    movement_date: str
    destination: str
    supply_name: str
    drink_variant: str = "N/A"
    dispatched_purchase_qty: float = Field(..., gt=0)


class SaleCreate(BaseModel):
    sale_date: str
    location_name: str
    size_oz: str
    drink_type: str
    units_sold: int = Field(..., gt=0)
    addon_name: Optional[str] = None


class WasteCreate(BaseModel):
    waste_date: str
    location_name: str
    supply_name: str
    drink_variant: str = "N/A"
    removed_purchase_qty: float = Field(..., gt=0)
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
    low_bodega = bodega_df[bodega_df["stock_actual_bodega"] <= bodega_df["min_stock_alert"]]
    for _, row in low_bodega.iterrows():
        alerts.append({
            "type": "stock",
            "level": "danger",
            "message": f"Stock Bajo en Bodega Central: {row['supply_name']} ({row['drink_variant']}) — Disponible: {row['stock_actual_bodega']} {row['purchase_unit']}",
        })

    low_points = points_df[points_df["stock_actual_punto"] <= (points_df["min_stock_alert"] * 0.4)]
    for _, row in low_points.head(6).iterrows():
        alerts.append({
            "type": "stock",
            "level": "warning",
            "message": f"Reposición en {row['destination']}: {row['supply_name']} ({row['drink_variant']}) — Saldo: {row['stock_actual_punto']} {row['purchase_unit']}",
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
            "message": f"Lote FEFO {row['invoice_number']} ({row['supply_name']} - {row['remaining_qty']} disp.): {status_lbl} ({row['expiration_date']})",
        })

    size_chart = (
        sales_filtered.groupby(["size_oz", "drink_type"], as_index=False)["net_profit_cop"]
        .sum()
        .to_dict(orient="records")
    )

    conn.close()
    return {
        "kpis": kpis,
        "alerts": alerts,
        "profit_by_location": profit_df.to_dict(orient="records"),
        "profit_by_size": size_chart,
        "bodega_stock": bodega_df.to_dict(orient="records"),
        "points_stock": points_filtered.to_dict(orient="records"),
        "recent_dispatches": dispatches_df.to_dict(orient="records"),
        "recent_waste": waste_df.to_dict(orient="records"),
    }


@app.post("/api/invoices")
def create_invoice(payload: InvoiceCreate):
    conn = get_connection()
    if payload.supply_name == "Liquido para granizados":
        final_var = "Sin Licor" if payload.drink_variant == "Sin Licor" else "Con Licor"
        bag_price = payload.bag_cost_licor if final_var == "Con Licor" else int(round(payload.bag_cost_licor * 0.70))
        unit_cost = bag_price * 4
    else:
        final_var = "N/A"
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
    final_var = payload.drink_variant if payload.supply_name == "Liquido para granizados" else "N/A"
    try:
        fefo_trace = consume_bodega_fefo(
            conn, payload.supply_name, final_var, payload.dispatched_purchase_qty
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
    return {"status": "ok", "fefo_trace": fefo_trace}


@app.post("/api/sales")
def create_sale(payload: SaleCreate):
    conn = get_connection()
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
    final_var = payload.drink_variant if payload.supply_name == "Liquido para granizados" else "N/A"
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
                conn, payload.supply_name, final_var, payload.removed_purchase_qty
            )
            reason_text = f"{payload.reason} [FEFO: {fefo_trace}]"
        except ValueError as exc:
            conn.close()
            raise HTTPException(status_code=400, detail=str(exc))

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


# ==================== FRONTEND WEB ====================
@app.get("/", response_class=HTMLResponse)
def serve_frontend():
    return """<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Granizados Ops & FEFO Warehouse BI</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
  <script src="https://cdn.tailwindcss.com"></script>
  <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
  <script>
    tailwind.config = {
      theme: {
        extend: {
          fontFamily: { sans: ['Inter', 'sans-serif'] },
          colors: {
            navy: { 900: '#09192B', 800: '#0F2942', 700: '#163B5E' },
            brand: { 500: '#0D9488', 600: '#0F766E' }
          }
        }
      }
    }
  </script>
  <style>
    body { background-color: #F4F7FA; }
    .glass-card { background: #FFFFFF; border: 1px solid #E2E8F0; box-shadow: 0 1px 3px rgba(15, 41, 66, 0.04), 0 4px 12px rgba(15, 41, 66, 0.02); }
    .tab-active { border-bottom: 2px solid #0D9488; color: #0F2942; font-weight: 700; }
    .tab-inactive { color: #64748B; font-weight: 500; }
    .tab-inactive:hover { color: #0F2942; }
  </style>
</head>
<body class="text-slate-800 antialiased">

  <!-- Toast Notification -->
  <div id="toast" class="fixed bottom-5 right-5 z-50 hidden transform transition-all duration-300 max-w-md rounded-xl shadow-xl border px-4 py-3 text-sm font-medium flex items-center gap-3"></div>

  <!-- Top Navbar -->
  <header class="bg-gradient-to-r from-navy-900 via-navy-800 to-navy-700 text-white sticky top-0 z-40 shadow-lg">
    <div class="max-w-7xl mx-auto px-6 py-4 flex flex-wrap justify-between items-center gap-4">
      <div class="flex items-center gap-3.5">
        <div class="h-10 w-10 rounded-xl bg-teal-500/20 border border-teal-400/30 flex items-center justify-center text-teal-300 font-extrabold text-lg">
          G
        </div>
        <div>
          <div class="flex items-center gap-2">
            <h1 class="text-lg font-bold tracking-tight">Granizados Warehouse & FEFO Control</h1>
            <span class="text-[10px] uppercase tracking-wider font-semibold bg-teal-500/20 text-teal-300 border border-teal-400/30 px-2 py-0.5 rounded-full">v2.0 Live</span>
          </div>
          <p class="text-xs text-slate-300">Bodega Central · Cabecera · Cañaveral · Cuadra Play</p>
        </div>
      </div>

      <div class="flex flex-wrap items-center gap-2.5">
        <div class="relative">
          <select id="locFilter" onchange="loadDashboard()" class="bg-navy-900/80 hover:bg-navy-900 text-white text-xs font-medium rounded-lg pl-3 pr-8 py-2.5 border border-slate-600/80 focus:outline-none focus:border-teal-400">
            <option value="ALL">Todas las Sedes (Consolidado)</option>
            <option value="Cabecera">Sede Cabecera (Cupo: 110 cajas)</option>
            <option value="Cañaveral">Sede Cañaveral (Cupo: 109 cajas)</option>
            <option value="Cuadra Play">Sede Cuadra Play (Cupo: 111 cajas)</option>
          </select>
        </div>
        <a href="/api/export-excel" class="bg-teal-600 hover:bg-teal-500 transition text-white text-xs font-semibold px-4 py-2.5 rounded-lg shadow-sm flex items-center gap-1.5">
          <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 16v1a3 3 0 003 3h10a3 3 0 003-3v-1m-4-4l-4 4m0 0l-4-4m4 4V4"/></svg>
          Exportar Excel
        </a>
        <a href="/docs" target="_blank" class="bg-white/10 hover:bg-white/20 transition text-slate-200 text-xs font-medium px-3.5 py-2.5 rounded-lg border border-white/10">
          API Docs
        </a>
      </div>
    </div>
  </header>

  <main class="max-w-7xl mx-auto px-6 py-7 space-y-7">

    <!-- KPI Cards -->
    <section class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-5 gap-4">
      <div class="glass-card rounded-xl p-5 relative overflow-hidden">
        <div class="flex justify-between items-start">
          <p class="text-[11px] font-semibold uppercase tracking-wider text-slate-400">Ingresos Brutos</p>
          <span class="p-1.5 rounded-lg bg-slate-100 text-navy-800 text-xs font-bold">$</span>
        </div>
        <p id="kpiRev" class="text-xl font-extrabold text-slate-900 mt-2">$0</p>
        <p class="text-[11px] text-slate-400 mt-1">Ventas + adiciones</p>
      </div>

      <div class="glass-card rounded-xl p-5 relative overflow-hidden">
        <div class="flex justify-between items-start">
          <p class="text-[11px] font-semibold uppercase tracking-wider text-slate-400">Costo Insumos (COGS)</p>
          <span class="p-1.5 rounded-lg bg-slate-100 text-slate-600 text-xs font-bold">BOM</span>
        </div>
        <p id="kpiCogs" class="text-xl font-extrabold text-slate-700 mt-2">$0</p>
        <p class="text-[11px] text-slate-400 mt-1">Líquido + receta toppings</p>
      </div>

      <div class="glass-card rounded-xl p-5 relative overflow-hidden">
        <div class="flex justify-between items-start">
          <p class="text-[11px] font-semibold uppercase tracking-wider text-slate-400">Mermas & Vencimientos</p>
          <span class="p-1.5 rounded-lg bg-rose-50 text-rose-600 text-xs font-bold">!</span>
        </div>
        <p id="kpiWaste" class="text-xl font-extrabold text-rose-600 mt-2">$0</p>
        <p class="text-[11px] text-rose-400 mt-1">Descontado de utilidad</p>
      </div>

      <div class="glass-card rounded-xl p-5 relative overflow-hidden ring-1 ring-teal-500/20 bg-gradient-to-br from-white to-teal-50/30">
        <div class="flex justify-between items-start">
          <p class="text-[11px] font-semibold uppercase tracking-wider text-teal-700">Ganancia Neta Real</p>
          <span id="kpiMarginBadge" class="px-2 py-0.5 rounded-full bg-teal-100 text-teal-800 text-[10px] font-bold">0%</span>
        </div>
        <p id="kpiNet" class="text-xl font-extrabold text-teal-700 mt-2">$0</p>
        <p class="text-[11px] text-teal-600/80 mt-1">Margen neto post-merma</p>
      </div>

      <div class="glass-card rounded-xl p-5 relative overflow-hidden">
        <div class="flex justify-between items-start">
          <p class="text-[11px] font-semibold uppercase tracking-wider text-slate-400">Vasos Servidos</p>
          <span class="p-1.5 rounded-lg bg-sky-50 text-sky-600 text-xs font-bold">OZ</span>
        </div>
        <p id="kpiDrinks" class="text-xl font-extrabold text-sky-700 mt-2">0</p>
        <p class="text-[11px] text-slate-400 mt-1">Unidades totales (8oz–32oz)</p>
      </div>
    </section>

    <!-- Alerts & Branch Quotas -->
    <section class="grid grid-cols-1 lg:grid-cols-3 gap-6">
      <div class="lg:col-span-2 glass-card rounded-xl p-5">
        <div class="flex items-center justify-between mb-3">
          <h2 class="text-xs font-bold uppercase tracking-wider text-slate-500">Alertas Operativas (Stock Mínimo & Lotes FEFO)</h2>
          <span id="alertCounter" class="text-[11px] font-semibold px-2.5 py-0.5 rounded-full bg-slate-100 text-slate-600">0 alertas</span>
        </div>
        <div id="alertsBox" class="grid grid-cols-1 md:grid-cols-2 gap-2.5 text-xs max-h-48 overflow-y-auto pr-1"></div>
      </div>

      <div class="glass-card rounded-xl p-5 flex flex-col justify-between">
        <div>
          <h2 class="text-xs font-bold uppercase tracking-wider text-slate-500 mb-3">Cupos Mensuales de Líquido</h2>
          <div id="quotasBox" class="space-y-3 text-xs"></div>
        </div>
        <p class="text-[11px] text-slate-400 mt-3 pt-2 border-t border-slate-100">Rendimiento: 1 caja (4×6L) = 892.69 oz servidas (+10% expansión).</p>
      </div>
    </section>

    <!-- Analytics Charts -->
    <section class="grid grid-cols-1 lg:grid-cols-2 gap-6">
      <div class="glass-card rounded-xl p-5">
        <div class="flex items-center justify-between mb-4">
          <div>
            <h3 class="text-sm font-bold text-slate-800">Desempeño Financiero por Sede</h3>
            <p class="text-xs text-slate-400">Comparativa de ingresos brutos vs ganancia neta real (COP)</p>
          </div>
        </div>
        <canvas id="chartLocations" height="155"></canvas>
      </div>

      <div class="glass-card rounded-xl p-5">
        <div class="flex items-center justify-between mb-4">
          <div>
            <h3 class="text-sm font-bold text-slate-800">Rentabilidad por Formato de Vaso</h3>
            <p class="text-xs text-slate-400">Con Licor (incluye Promo 2x L-M-X) vs Sin Licor (-30% costo base)</p>
          </div>
        </div>
        <canvas id="chartSizes" height="155"></canvas>
      </div>
    </section>

    <!-- Operational Forms -->
    <section class="grid grid-cols-1 lg:grid-cols-3 gap-6">
      <!-- 1. Facturas -->
      <div class="glass-card rounded-xl p-5 space-y-3.5">
        <div class="flex items-center justify-between border-b border-slate-100 pb-3">
          <h3 class="text-sm font-bold text-navy-800">1. Ingreso Manual de Factura</h3>
          <span class="text-[10px] font-semibold bg-slate-100 text-slate-600 px-2 py-0.5 rounded">Entrada Bodega</span>
        </div>
        <div>
          <label class="block text-[11px] font-medium text-slate-500 mb-1">Número de Factura</label>
          <input id="invNum" type="text" placeholder="Ej. FAC-3050" class="w-full border border-slate-200 rounded-lg px-3 py-2 text-xs focus:outline-none focus:border-teal-500" />
        </div>
        <div class="grid grid-cols-2 gap-2.5">
          <div>
            <label class="block text-[11px] font-medium text-slate-500 mb-1">Fecha</label>
            <input id="invDate" type="date" value="2026-12-15" class="w-full border border-slate-200 rounded-lg px-2.5 py-2 text-xs" />
          </div>
          <div>
            <label class="block text-[11px] font-medium text-slate-500 mb-1">Sede Financiadora</label>
            <select id="invBuyer" class="w-full border border-slate-200 rounded-lg px-2.5 py-2 text-xs bg-white">
              <option>Cabecera</option><option>Cañaveral</option><option>Cuadra Play</option>
            </select>
          </div>
        </div>
        <div>
          <label class="block text-[11px] font-medium text-slate-500 mb-1">Insumo</label>
          <select id="invSupply" class="w-full border border-slate-200 rounded-lg px-3 py-2 text-xs bg-white">
            <option>Liquido para granizados</option><option>Gomas</option><option>Xballs</option>
            <option>Candys</option><option>Banderas</option><option>Sandias</option><option>Bombones</option>
          </select>
        </div>
        <div class="grid grid-cols-2 gap-2.5">
          <div>
            <label class="block text-[11px] font-medium text-slate-500 mb-1">Variante</label>
            <select id="invVar" class="w-full border border-slate-200 rounded-lg px-2.5 py-2 text-xs bg-white">
              <option>Con Licor</option><option>Sin Licor</option><option>N/A</option>
            </select>
          </div>
          <div>
            <label class="block text-[11px] font-medium text-slate-500 mb-1">Cajas / Paquetes</label>
            <input id="invQty" type="number" value="10" min="1" class="w-full border border-slate-200 rounded-lg px-2.5 py-2 text-xs" />
          </div>
        </div>
        <div class="grid grid-cols-2 gap-2.5">
          <div>
            <label class="block text-[11px] font-medium text-slate-500 mb-1">Bolsa Licor ($40k–$60k)</label>
            <input id="invBagCost" type="number" value="50000" min="40000" max="60000" step="1000" class="w-full border border-slate-200 rounded-lg px-2.5 py-2 text-xs" />
          </div>
          <div>
            <label class="block text-[11px] font-medium text-slate-500 mb-1">Vencimiento Lote</label>
            <input id="invExp" type="date" value="2027-02-15" class="w-full border border-slate-200 rounded-lg px-2.5 py-2 text-xs" />
          </div>
        </div>
        <button onclick="submitInvoice()" class="w-full bg-navy-800 hover:bg-navy-900 transition text-white text-xs font-semibold py-2.5 rounded-lg shadow-sm">
          Registrar Factura en Bodega
        </button>
      </div>

      <!-- 2. Ventas y Despachos FEFO -->
      <div class="glass-card rounded-xl p-5 space-y-3.5">
        <div class="flex items-center justify-between border-b border-slate-100 pb-3">
          <h3 class="text-sm font-bold text-teal-700">2. Ventas & Despachos FEFO</h3>
          <span class="text-[10px] font-semibold bg-teal-50 text-teal-700 px-2 py-0.5 rounded">Promo 2x L-M-X</span>
        </div>
        <div class="grid grid-cols-2 gap-2.5">
          <input id="saleDate" type="date" value="2026-12-15" class="w-full border border-slate-200 rounded-lg px-2.5 py-2 text-xs" />
          <select id="saleLoc" class="w-full border border-slate-200 rounded-lg px-2.5 py-2 text-xs bg-white">
            <option>Cabecera</option><option>Cañaveral</option><option>Cuadra Play</option>
          </select>
        </div>
        <div class="grid grid-cols-2 gap-2.5">
          <select id="saleSize" class="w-full border border-slate-200 rounded-lg px-2.5 py-2 text-xs bg-white">
            <option>8oz</option><option>12oz</option><option selected>16oz</option>
            <option>20oz</option><option>24oz</option><option>32oz</option>
          </select>
          <select id="saleType" class="w-full border border-slate-200 rounded-lg px-2.5 py-2 text-xs bg-white">
            <option>Con Licor</option><option>Sin Licor</option>
          </select>
        </div>
        <div class="grid grid-cols-2 gap-2.5">
          <input id="saleUnits" type="number" value="2" min="1" placeholder="Vasos" class="w-full border border-slate-200 rounded-lg px-2.5 py-2 text-xs" />
          <select id="saleAddon" class="w-full border border-slate-200 rounded-lg px-2.5 py-2 text-xs bg-white">
            <option value="">Sin Adición Extra</option>
            <option>3 Gomas Extra</option><option>1 Candy Extra</option><option>1 Bandera Extra</option>
            <option>1 Sandia Extra</option><option>1 Bombon Extra</option><option>1 Cucharada Perlas Extra</option>
          </select>
        </div>
        <button onclick="submitSale()" class="w-full bg-teal-600 hover:bg-teal-500 transition text-white text-xs font-semibold py-2.5 rounded-lg shadow-sm">
          Registrar Venta en Punto
        </button>

        <div class="pt-3 border-t border-slate-100 space-y-2">
          <p class="text-[11px] font-bold uppercase tracking-wider text-slate-400">Despacho Bodega Central → Punto</p>
          <div class="grid grid-cols-2 gap-2">
            <select id="dispDest" class="border border-slate-200 rounded-lg px-2 py-1.5 text-xs bg-white"><option>Cabecera</option><option>Cañaveral</option><option>Cuadra Play</option></select>
            <select id="dispSup" class="border border-slate-200 rounded-lg px-2 py-1.5 text-xs bg-white"><option>Liquido para granizados</option><option>Gomas</option><option>Xballs</option><option>Candys</option><option>Banderas</option><option>Sandias</option><option>Bombones</option></select>
          </div>
          <div class="grid grid-cols-2 gap-2">
            <select id="dispVar" class="border border-slate-200 rounded-lg px-2 py-1.5 text-xs bg-white"><option>Con Licor</option><option>Sin Licor</option><option>N/A</option></select>
            <input id="dispQty" type="number" value="2" min="1" class="border border-slate-200 rounded-lg px-2 py-1.5 text-xs" />
          </div>
          <button onclick="submitDispatch()" class="w-full bg-slate-700 hover:bg-slate-800 transition text-white text-xs font-semibold py-2 rounded-lg">
            Despachar con Trazabilidad FEFO
          </button>
        </div>
      </div>

      <!-- 3. Retiros por Vencimiento / Daño -->
      <div class="glass-card rounded-xl p-5 space-y-3.5 flex flex-col justify-between">
        <div class="space-y-3.5">
          <div class="flex items-center justify-between border-b border-slate-100 pb-3">
            <h3 class="text-sm font-bold text-rose-700">3. Control de Mermas & Bajas</h3>
            <span class="text-[10px] font-semibold bg-rose-50 text-rose-700 px-2 py-0.5 rounded">Vencimiento / Daño</span>
          </div>
          <div class="grid grid-cols-2 gap-2.5">
            <div>
              <label class="block text-[11px] font-medium text-slate-500 mb-1">Fecha Retiro</label>
              <input id="wasteDate" type="date" value="2026-12-15" class="w-full border border-slate-200 rounded-lg px-2.5 py-2 text-xs" />
            </div>
            <div>
              <label class="block text-[11px] font-medium text-slate-500 mb-1">Ubicación</label>
              <select id="wasteLoc" class="w-full border border-slate-200 rounded-lg px-2.5 py-2 text-xs bg-white">
                <option>Bodega Central</option><option>Cabecera</option><option>Cañaveral</option><option>Cuadra Play</option>
              </select>
            </div>
          </div>
          <div>
            <label class="block text-[11px] font-medium text-slate-500 mb-1">Insumo Afectado</label>
            <select id="wasteSup" class="w-full border border-slate-200 rounded-lg px-3 py-2 text-xs bg-white">
              <option>Liquido para granizados</option><option>Gomas</option><option>Xballs</option>
              <option>Candys</option><option>Banderas</option><option>Sandias</option><option>Bombones</option>
            </select>
          </div>
          <div class="grid grid-cols-2 gap-2.5">
            <div>
              <label class="block text-[11px] font-medium text-slate-500 mb-1">Variante</label>
              <select id="wasteVar" class="w-full border border-slate-200 rounded-lg px-2.5 py-2 text-xs bg-white">
                <option>Con Licor</option><option>Sin Licor</option><option>N/A</option>
              </select>
            </div>
            <div>
              <label class="block text-[11px] font-medium text-slate-500 mb-1">Cantidad Baja</label>
              <input id="wasteQty" type="number" value="1" step="0.25" min="0.25" class="w-full border border-slate-200 rounded-lg px-2.5 py-2 text-xs" />
            </div>
          </div>
          <div>
            <label class="block text-[11px] font-medium text-slate-500 mb-1">Causal de Retiro</label>
            <select id="wasteReason" class="w-full border border-slate-200 rounded-lg px-3 py-2 text-xs bg-white">
              <option>Vencimiento</option><option>Daño en Bodega</option><option>Daño en Punto</option>
            </select>
          </div>
        </div>
        <button onclick="submitWaste()" class="w-full bg-rose-600 hover:bg-rose-700 transition text-white text-xs font-semibold py-2.5 rounded-lg shadow-sm">
          Confirmar Baja de Inventario
        </button>
      </div>
    </section>

    <!-- Data Tables -->
    <section class="grid grid-cols-1 lg:grid-cols-2 gap-6">
      <div class="glass-card rounded-xl p-5 overflow-x-auto">
        <div class="flex items-center justify-between mb-3">
          <h3 class="text-sm font-bold text-slate-800">Saldos Vivos en Bodega Central (FEFO)</h3>
          <span class="text-[11px] text-slate-400">Cajas / Paquetes</span>
        </div>
        <table class="w-full text-left text-xs border-collapse">
          <thead>
            <tr class="border-b border-slate-200 text-[11px] text-slate-400 uppercase">
              <th class="py-2.5 px-2">Insumo</th>
              <th class="py-2.5 px-2">Variante</th>
              <th class="py-2.5 px-2 text-right">Entradas</th>
              <th class="py-2.5 px-2 text-right">Salidas</th>
              <th class="py-2.5 px-2 text-right">Mermas</th>
              <th class="py-2.5 px-2 text-right">Disponible</th>
            </tr>
          </thead>
          <tbody id="bodegaTable" class="divide-y divide-slate-100"></tbody>
        </table>
      </div>

      <div class="glass-card rounded-xl p-5 overflow-x-auto">
        <div class="flex items-center justify-between mb-3">
          <h3 class="text-sm font-bold text-slate-800">Bitácora de Despachos & Trazabilidad FEFO</h3>
          <span class="text-[11px] text-slate-400">Últimos movimientos</span>
        </div>
        <table class="w-full text-left text-xs border-collapse">
          <thead>
            <tr class="border-b border-slate-200 text-[11px] text-slate-400 uppercase">
              <th class="py-2.5 px-2">Fecha</th>
              <th class="py-2.5 px-2">Destino</th>
              <th class="py-2.5 px-2">Insumo</th>
              <th class="py-2.5 px-2 text-right">Cant.</th>
              <th class="py-2.5 px-2">Lotes Descontados</th>
            </tr>
          </thead>
          <tbody id="dispatchTable" class="divide-y divide-slate-100"></tbody>
        </table>
      </div>
    </section>

  </main>

  <script>
    let locChart, sizeChart;
    const fmtCOP = (n) => '$' + Math.round(n).toLocaleString('es-CO');

    function showToast(msg, isError = false) {
      const t = document.getElementById('toast');
      t.className = `fixed bottom-5 right-5 z-50 max-w-md rounded-xl shadow-xl border px-4 py-3 text-xs font-semibold flex items-center gap-2.5 transition-all ${
        isError ? 'bg-rose-950 text-rose-100 border-rose-700' : 'bg-navy-900 text-teal-200 border-teal-600/50'
      }`;
      t.innerHTML = `<span>${isError ? '⚠️' : '✅'}</span><span>${msg}</span>`;
      t.classList.remove('hidden');
      setTimeout(() => t.classList.add('hidden'), 4500);
    }

    async function loadDashboard() {
      const loc = document.getElementById('locFilter').value;
      const res = await fetch(`/api/dashboard?location=${encodeURIComponent(loc)}`);
      const data = await res.json();

      document.getElementById('kpiRev').innerText = fmtCOP(data.kpis.total_revenue_cop);
      document.getElementById('kpiCogs').innerText = fmtCOP(data.kpis.total_cogs_cop);
      document.getElementById('kpiWaste').innerText = fmtCOP(data.kpis.waste_loss_cop);
      document.getElementById('kpiNet').innerText = fmtCOP(data.kpis.net_profit_cop);
      document.getElementById('kpiDrinks').innerText = data.kpis.total_drinks.toLocaleString('es-CO');

      const marginPct = data.kpis.total_revenue_cop > 0
        ? ((data.kpis.net_profit_cop / data.kpis.total_revenue_cop) * 100).toFixed(1)
        : '0.0';
      document.getElementById('kpiMarginBadge').innerText = `${marginPct}% margen`;

      // Alerts
      document.getElementById('alertCounter').innerText = `${data.alerts.length} activas`;
      const alertsBox = document.getElementById('alertsBox');
      alertsBox.innerHTML = data.alerts.length === 0
        ? '<div class="col-span-2 p-3 bg-emerald-50 text-emerald-700 rounded-lg border border-emerald-200 font-medium">Todo en orden: niveles de stock y fechas de vencimiento dentro de parámetros.</div>'
        : data.alerts.map(a => `
            <div class="p-2.5 rounded-lg border flex items-start gap-2 ${
              a.level === 'danger'
                ? 'bg-rose-50/80 text-rose-800 border-rose-200'
                : 'bg-amber-50/80 text-amber-900 border-amber-200'
            }">
              <span class="mt-0.5">${a.level === 'danger' ? '🔴' : '🟡'}</span>
              <span>${a.message}</span>
            </div>
          `).join('');

      // Quotas Progress Bars
      document.getElementById('quotasBox').innerHTML = data.profit_by_location.map(l => {
        const estBoxesUsed = Math.min(100, Math.round((l.total_drinks_sold / (l.monthly_box_quota * 110)) * 100));
        return `
          <div>
            <div class="flex justify-between font-semibold text-slate-700 mb-1">
              <span>${l.location_name}</span>
              <span class="text-teal-700">${l.monthly_box_quota} cajas/mes</span>
            </div>
            <div class="w-full bg-slate-100 rounded-full h-2">
              <div class="bg-teal-600 h-2 rounded-full" style="width: ${estBoxesUsed}%"></div>
            </div>
          </div>
        `;
      }).join('');

      // Bodega Table
      document.getElementById('bodegaTable').innerHTML = data.bodega_stock.map(r => {
        const isLow = r.stock_actual_bodega <= r.min_stock_alert;
        return `
          <tr class="hover:bg-slate-50/80 transition">
            <td class="py-2.5 px-2 font-semibold text-slate-800">${r.supply_name}</td>
            <td class="py-2.5 px-2">
              <span class="px-2 py-0.5 rounded-full text-[10px] font-semibold ${
                r.drink_variant === 'Con Licor' ? 'bg-indigo-50 text-indigo-700' :
                r.drink_variant === 'Sin Licor' ? 'bg-sky-50 text-sky-700' : 'bg-slate-100 text-slate-600'
              }">${r.drink_variant}</span>
            </td>
            <td class="py-2.5 px-2 text-right text-slate-600">${r.purchased_qty}</td>
            <td class="py-2.5 px-2 text-right text-slate-600">${r.dispatched_qty}</td>
            <td class="py-2.5 px-2 text-right text-rose-600">${r.wasted_qty}</td>
            <td class="py-2.5 px-2 text-right font-bold ${isLow ? 'text-rose-600' : 'text-teal-700'}">
              ${r.stock_actual_bodega}
            </td>
          </tr>
        `;
      }).join('');

      // Dispatch Table
      document.getElementById('dispatchTable').innerHTML = data.recent_dispatches.map(d => `
        <tr class="hover:bg-slate-50/80 transition">
          <td class="py-2.5 px-2 text-slate-500 whitespace-nowrap">${d.movement_date}</td>
          <td class="py-2.5 px-2 font-semibold text-navy-800">${d.destination}</td>
          <td class="py-2.5 px-2 text-slate-700">${d.supply_name}</td>
          <td class="py-2.5 px-2 text-right font-bold text-slate-800">${d.dispatched_purchase_qty}</td>
          <td class="py-2.5 px-2 text-[11px] text-slate-500">${d.source_invoices_trace || '-'}</td>
        </tr>
      `).join('');

      // Chart 1: Locations
      if (locChart) locChart.destroy();
      locChart = new Chart(document.getElementById('chartLocations'), {
        type: 'bar',
        data: {
          labels: data.profit_by_location.map(x => x.location_name),
          datasets: [
            { label: 'Ingresos Brutos', data: data.profit_by_location.map(x => x.total_revenue_cop), backgroundColor: '#0F2942', borderRadius: 6 },
            { label: 'Ganancia Neta Real', data: data.profit_by_location.map(x => x.net_profit_after_waste_cop), backgroundColor: '#0D9488', borderRadius: 6 }
          ]
        },
        options: {
          responsive: true,
          plugins: { legend: { position: 'bottom', labels: { boxWidth: 12, font: { family: 'Inter', size: 11 } } } },
          scales: { y: { grid: { color: '#F1F5F9' }, ticks: { font: { size: 10 } } }, x: { grid: { display: false } } }
        }
      });

      // Chart 2: Sizes
      const sizes = ['8oz', '12oz', '16oz', '20oz', '24oz', '32oz'];
      const licorData = sizes.map(s => (data.profit_by_size.find(x => x.size_oz === s && x.drink_type === 'Con Licor') || {}).net_profit_cop || 0);
      const sinData = sizes.map(s => (data.profit_by_size.find(x => x.size_oz === s && x.drink_type === 'Sin Licor') || {}).net_profit_cop || 0);

      if (sizeChart) sizeChart.destroy();
      sizeChart = new Chart(document.getElementById('chartSizes'), {
        type: 'bar',
        data: {
          labels: sizes,
          datasets: [
            { label: 'Con Licor', data: licorData, backgroundColor: '#163B5E', borderRadius: 6 },
            { label: 'Sin Licor', data: sinData, backgroundColor: '#38BDF8', borderRadius: 6 }
          ]
        },
        options: {
          responsive: true,
          plugins: { legend: { position: 'bottom', labels: { boxWidth: 12, font: { family: 'Inter', size: 11 } } } },
          scales: { y: { grid: { color: '#F1F5F9' }, ticks: { font: { size: 10 } } }, x: { grid: { display: false } } }
        }
      });
    }

    async function handleApiResponse(res, successFormatter) {
      const out = await res.json();
      if (!res.ok) {
        showToast(out.detail || 'Operación rechazada por validación de inventario', true);
        return;
      }
      showToast(successFormatter(out), false);
      loadDashboard();
    }

    async function submitInvoice() {
      const payload = {
        invoice_number: document.getElementById('invNum').value || 'FAC-' + Date.now().toString().slice(-5),
        invoice_date: document.getElementById('invDate').value,
        buyer_location: document.getElementById('invBuyer').value,
        supply_name: document.getElementById('invSupply').value,
        drink_variant: document.getElementById('invVar').value,
        purchase_qty: parseFloat(document.getElementById('invQty').value),
        bag_cost_licor: parseInt(document.getElementById('invBagCost').value),
        expiration_date: document.getElementById('invExp').value
      };
      const res = await fetch('/api/invoices', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload) });
      await handleApiResponse(res, out => `Factura registrada por ${fmtCOP(out.total_cost_cop)} COP`);
    }

    async function submitSale() {
      const payload = {
        sale_date: document.getElementById('saleDate').value,
        location_name: document.getElementById('saleLoc').value,
        size_oz: document.getElementById('saleSize').value,
        drink_type: document.getElementById('saleType').value,
        units_sold: parseInt(document.getElementById('saleUnits').value),
        addon_name: document.getElementById('saleAddon').value
      };
      const res = await fetch('/api/sales', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload) });
      await handleApiResponse(res, out => `Venta registrada${out.promo_applied ? ' (Promo 2x L-M-X)' : ''} · Utilidad neta: ${fmtCOP(out.net_profit_cop)} COP`);
    }

    async function submitDispatch() {
      const payload = {
        movement_date: document.getElementById('saleDate').value,
        destination: document.getElementById('dispDest').value,
        supply_name: document.getElementById('dispSup').value,
        drink_variant: document.getElementById('dispVar').value,
        dispatched_purchase_qty: parseFloat(document.getElementById('dispQty').value)
      };
      const res = await fetch('/api/dispatches', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload) });
      await handleApiResponse(res, out => `Despacho FEFO completado (${out.fefo_trace})`);
    }

    async function submitWaste() {
      const payload = {
        waste_date: document.getElementById('wasteDate').value,
        location_name: document.getElementById('wasteLoc').value,
        supply_name: document.getElementById('wasteSup').value,
        drink_variant: document.getElementById('wasteVar').value,
        removed_purchase_qty: parseFloat(document.getElementById('wasteQty').value),
        reason: document.getElementById('wasteReason').value
      };
      const res = await fetch('/api/waste', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload) });
      await handleApiResponse(res, out => `Baja registrada · Pérdida contabilizada: ${fmtCOP(out.total_loss_cop)} COP`);
    }

    loadDashboard();
  </script>
</body>
</html>
"""
