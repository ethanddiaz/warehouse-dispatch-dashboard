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
  <title>Granizados ERP · Warehouse & FEFO Logistics</title>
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
            navy: { 950: '#06111E', 900: '#09192B', 800: '#0F2942', 700: '#163B5E' },
            brand: { 500: '#0D9488', 600: '#0F766E' }
          }
        }
      }
    }
  </script>
  <style>
    body { background-color: #F1F5F9; }
    .card { background: #FFFFFF; border: 1px solid #E2E8F0; border-radius: 0.85rem; box-shadow: 0 1px 2px rgba(15, 41, 66, 0.04); }
    .nav-btn.active { background-color: rgba(13, 148, 136, 0.16); color: #5EEAD4; border-left: 3px solid #14B8A6; }
    .nav-btn { color: #94A3B8; border-left: 3px solid transparent; }
    .nav-btn:hover { background-color: rgba(255, 255, 255, 0.05); color: #F8FAFC; }
  </style>
</head>
<body class="text-slate-800 antialiased flex min-h-screen">

  <!-- Toast Notification -->
  <div id="toast" class="fixed bottom-5 right-5 z-50 hidden max-w-md rounded-xl shadow-2xl border px-4 py-3 text-xs font-semibold flex items-center gap-2.5"></div>

  <!-- Sidebar Navigation -->
  <aside class="w-64 bg-navy-950 text-white flex-shrink-0 hidden md:flex flex-col justify-between sticky top-0 h-screen">
    <div>
      <div class="p-6 border-b border-white/10 flex items-center gap-3">
        <div class="h-9 w-9 rounded-lg bg-teal-500 flex items-center justify-center text-navy-950 font-black text-lg shadow">
          G
        </div>
        <div>
          <span class="font-bold text-sm tracking-tight block">Granizados ERP</span>
          <span class="text-[11px] text-teal-400 font-medium">Logística & FEFO BI</span>
        </div>
      </div>

      <nav class="p-3 space-y-1 text-xs font-medium mt-2">
        <p class="px-3 pt-2 pb-1 text-[10px] uppercase tracking-wider text-slate-500 font-bold">Analítica</p>
        <button onclick="switchView('overview', this)" class="nav-btn active w-full text-left px-3 py-2.5 rounded-r-lg flex items-center gap-2.5 transition">
          <span>📊</span> Resumen Ejecutivo
        </button>
        <button onclick="switchView('inventory', this)" class="nav-btn w-full text-left px-3 py-2.5 rounded-r-lg flex items-center gap-2.5 transition">
          <span>📦</span> Inventario & Trazabilidad FEFO
        </button>

        <p class="px-3 pt-4 pb-1 text-[10px] uppercase tracking-wider text-slate-500 font-bold">Operaciones</p>
        <button onclick="switchView('pos', this)" class="nav-btn w-full text-left px-3 py-2.5 rounded-r-lg flex items-center gap-2.5 transition">
          <span>🍹</span> Punto de Venta (Promo L-M-X)
        </button>
        <button onclick="switchView('warehouse', this)" class="nav-btn w-full text-left px-3 py-2.5 rounded-r-lg flex items-center gap-2.5 transition">
          <span>🚚</span> Bodega, Facturas & Despachos
        </button>
        <button onclick="switchView('waste', this)" class="nav-btn w-full text-left px-3 py-2.5 rounded-r-lg flex items-center gap-2.5 transition">
          <span>⚠️</span> Mermas & Vencimientos
        </button>
      </nav>
    </div>

    <div class="p-4 border-t border-white/10 space-y-2.5">
      <div class="bg-navy-900 rounded-lg p-3 text-[11px]">
        <div class="flex items-center justify-between text-slate-400 mb-1">
          <span>Motor SQLite</span>
          <span class="text-emerald-400 font-semibold">● Online</span>
        </div>
        <p class="text-slate-300">3 Sedes activas · FEFO activo</p>
      </div>
      <a href="/docs" target="_blank" class="block text-center bg-white/10 hover:bg-white/15 text-slate-200 text-xs font-semibold py-2 rounded-lg transition">
        Explorar API REST (/docs)
      </a>
    </div>
  </aside>

  <!-- Main Content Shell -->
  <div class="flex-1 flex flex-col min-w-0">

    <!-- Top Header -->
    <header class="bg-white border-b border-slate-200 px-6 py-3.5 sticky top-0 z-30 flex flex-wrap justify-between items-center gap-4">
      <div>
        <h1 id="pageTitle" class="text-base font-bold text-slate-900">Resumen Ejecutivo & Rentabilidad</h1>
        <p class="text-xs text-slate-500">Operación Centralizada · Cabecera, Cañaveral y Cuadra Play</p>
      </div>

      <div class="flex flex-wrap items-center gap-2.5">
        <!-- Mobile Nav -->
        <select onchange="switchView(this.value)" class="md:hidden border border-slate-300 rounded-lg px-2.5 py-2 text-xs bg-white font-semibold">
          <option value="overview">📊 Resumen</option>
          <option value="inventory">📦 Inventario FEFO</option>
          <option value="pos">🍹 Ventas POS</option>
          <option value="warehouse">🚚 Bodega y Facturas</option>
          <option value="waste">⚠️ Mermas</option>
        </select>

        <select id="locFilter" onchange="loadDashboard()" class="bg-slate-50 hover:bg-slate-100 text-slate-700 text-xs font-semibold rounded-lg px-3 py-2 border border-slate-300 focus:outline-none focus:border-teal-600">
          <option value="ALL">Todas las Sedes (Consolidado)</option>
          <option value="Cabecera">Cabecera (110 cajas/mes)</option>
          <option value="Cañaveral">Cañaveral (109 cajas/mes)</option>
          <option value="Cuadra Play">Cuadra Play (111 cajas/mes)</option>
        </select>

        <a href="/api/export-excel" class="bg-teal-600 hover:bg-teal-700 text-white text-xs font-semibold px-3.5 py-2 rounded-lg shadow-sm flex items-center gap-1.5 transition">
          <span>📥</span> Exportar Reporte (.xlsx)
        </a>
      </div>
    </header>

    <!-- Main Dynamic Workspace -->
    <main class="p-6 max-w-7xl w-full mx-auto space-y-6">

      <!-- KPI Strip (Visible in all views) -->
      <section class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-5 gap-4">
        <div class="card p-4">
          <p class="text-[11px] font-semibold uppercase tracking-wider text-slate-400">Ingresos Brutos</p>
          <p id="kpiRev" class="text-xl font-extrabold text-slate-900 mt-1.5">$0</p>
          <span class="text-[11px] text-slate-400">Facturación acumulada</span>
        </div>
        <div class="card p-4">
          <p class="text-[11px] font-semibold uppercase tracking-wider text-slate-400">Costo Insumos (COGS)</p>
          <p id="kpiCogs" class="text-xl font-extrabold text-slate-700 mt-1.5">$0</p>
          <span class="text-[11px] text-slate-400">Líquido + recetas BOM</span>
        </div>
        <div class="card p-4">
          <p class="text-[11px] font-semibold uppercase tracking-wider text-slate-400">Pérdidas Mermas</p>
          <p id="kpiWaste" class="text-xl font-extrabold text-rose-600 mt-1.5">$0</p>
          <span class="text-[11px] text-rose-400">Vencimientos y daños</span>
        </div>
        <div class="card p-4 border-teal-500/40 bg-gradient-to-br from-white to-teal-50/40">
          <div class="flex justify-between items-center">
            <p class="text-[11px] font-semibold uppercase tracking-wider text-teal-700">Utilidad Neta Real</p>
            <span id="kpiMarginBadge" class="px-2 py-0.5 rounded-full bg-teal-100 text-teal-800 text-[10px] font-bold">0%</span>
          </div>
          <p id="kpiNet" class="text-xl font-extrabold text-teal-700 mt-1.5">$0</p>
          <span class="text-[11px] text-teal-600">Post-mermas y promos</span>
        </div>
        <div class="card p-4">
          <p class="text-[11px] font-semibold uppercase tracking-wider text-slate-400">Vasos Vendidos</p>
          <p id="kpiDrinks" class="text-xl font-extrabold text-sky-700 mt-1.5">0</p>
          <span class="text-[11px] text-slate-400">Unidades (8oz a 32oz)</span>
        </div>
      </section>

      <!-- VIEW 1: OVERVIEW -->
      <div id="view-overview" class="space-y-6">
        <div class="grid grid-cols-1 lg:grid-cols-3 gap-6">
          <div class="lg:col-span-2 card p-5">
            <div class="flex items-center justify-between mb-3">
              <h2 class="text-xs font-bold uppercase tracking-wider text-slate-500">Alertas Operativas (Stock Crítico y Lotes FEFO)</h2>
              <span id="alertCounter" class="text-[11px] font-semibold px-2.5 py-0.5 rounded-full bg-slate-100 text-slate-600">0</span>
            </div>
            <div id="alertsBox" class="grid grid-cols-1 md:grid-cols-2 gap-2.5 text-xs max-h-48 overflow-y-auto pr-1"></div>
          </div>

          <div class="card p-5 flex flex-col justify-between">
            <div>
              <h2 class="text-xs font-bold uppercase tracking-wider text-slate-500 mb-3">Cupos Mensuales Asignados</h2>
              <div id="quotasBox" class="space-y-3.5 text-xs"></div>
            </div>
            <p class="text-[11px] text-slate-400 mt-4 pt-2 border-t border-slate-100">Rendimiento estándar: 1 caja (4×6L) = 892.69 oz servidas (+10% expansión).</p>
          </div>
        </div>

        <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
          <div class="card p-5">
            <h3 class="text-sm font-bold text-slate-800">Ingresos vs Utilidad Neta por Sede (COP)</h3>
            <p class="text-xs text-slate-400 mb-4">Comparativa financiera consolidada</p>
            <canvas id="chartLocations" height="160"></canvas>
          </div>
          <div class="card p-5">
            <h3 class="text-sm font-bold text-slate-800">Utilidad Neta por Tamaño y Variante</h3>
            <p class="text-xs text-slate-400 mb-4">Con Licor (incluye Promo 2x L-M-X) vs Sin Licor</p>
            <canvas id="chartSizes" height="160"></canvas>
          </div>
        </div>
      </div>

      <!-- VIEW 2: INVENTORY & FEFO -->
      <div id="view-inventory" class="hidden space-y-6">
        <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
          <div class="card p-5 overflow-x-auto">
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
                  <th class="py-2.5 px-2 text-right">Disponible</th>
                </tr>
              </thead>
              <tbody id="bodegaTable" class="divide-y divide-slate-100"></tbody>
            </table>
          </div>

          <div class="card p-5 overflow-x-auto">
            <div class="flex items-center justify-between mb-3">
              <h3 class="text-sm font-bold text-slate-800">Inventario Disponible en Puntos de Venta</h3>
              <span class="text-[11px] text-slate-400">Descontando ventas BOM</span>
            </div>
            <table class="w-full text-left text-xs border-collapse">
              <thead>
                <tr class="border-b border-slate-200 text-[11px] text-slate-400 uppercase">
                  <th class="py-2.5 px-2">Sede</th>
                  <th class="py-2.5 px-2">Insumo</th>
                  <th class="py-2.5 px-2">Variante</th>
                  <th class="py-2.5 px-2 text-right">Saldo Punto</th>
                </tr>
              </thead>
              <tbody id="pointsTable" class="divide-y divide-slate-100"></tbody>
            </table>
          </div>
        </div>

        <div class="card p-5 overflow-x-auto">
          <h3 class="text-sm font-bold text-slate-800 mb-3">Bitácora de Despachos & Trazabilidad FEFO</h3>
          <table class="w-full text-left text-xs border-collapse">
            <thead>
              <tr class="border-b border-slate-200 text-[11px] text-slate-400 uppercase">
                <th class="py-2.5 px-2">Fecha</th>
                <th class="py-2.5 px-2">Destino</th>
                <th class="py-2.5 px-2">Insumo</th>
                <th class="py-2.5 px-2 text-right">Cantidad</th>
                <th class="py-2.5 px-2">Lotes FEFO Descontados</th>
              </tr>
            </thead>
            <tbody id="dispatchTable" class="divide-y divide-slate-100"></tbody>
          </table>
        </div>
      </div>

      <!-- VIEW 3: POS SALES -->
      <div id="view-pos" class="hidden grid grid-cols-1 lg:grid-cols-3 gap-6">
        <div class="card p-6 space-y-4">
          <div class="border-b border-slate-100 pb-3">
            <h3 class="text-sm font-bold text-teal-700">Registrar Venta en Punto</h3>
            <p class="text-xs text-slate-400">Aplica tarifa 2x L-M-X y descuenta receta BOM</p>
          </div>
          <div class="grid grid-cols-2 gap-3">
            <div>
              <label class="block text-[11px] font-medium text-slate-500 mb-1">Fecha</label>
              <input id="saleDate" type="date" value="2026-12-15" class="w-full border border-slate-200 rounded-lg px-2.5 py-2 text-xs" />
            </div>
            <div>
              <label class="block text-[11px] font-medium text-slate-500 mb-1">Sede</label>
              <select id="saleLoc" class="w-full border border-slate-200 rounded-lg px-2.5 py-2 text-xs bg-white">
                <option>Cabecera</option><option>Cañaveral</option><option>Cuadra Play</option>
              </select>
            </div>
          </div>
          <div class="grid grid-cols-2 gap-3">
            <div>
              <label class="block text-[11px] font-medium text-slate-500 mb-1">Tamaño Vaso</label>
              <select id="saleSize" class="w-full border border-slate-200 rounded-lg px-2.5 py-2 text-xs bg-white">
                <option>8oz</option><option>12oz</option><option selected>16oz</option>
                <option>20oz</option><option>24oz</option><option>32oz</option>
              </select>
            </div>
            <div>
              <label class="block text-[11px] font-medium text-slate-500 mb-1">Variante</label>
              <select id="saleType" class="w-full border border-slate-200 rounded-lg px-2.5 py-2 text-xs bg-white">
                <option>Con Licor</option><option>Sin Licor</option>
              </select>
            </div>
          </div>
          <div class="grid grid-cols-2 gap-3">
            <div>
              <label class="block text-[11px] font-medium text-slate-500 mb-1">Cantidad Vasos</label>
              <input id="saleUnits" type="number" value="2" min="1" class="w-full border border-slate-200 rounded-lg px-2.5 py-2 text-xs" />
            </div>
            <div>
              <label class="block text-[11px] font-medium text-slate-500 mb-1">Adición Extra</label>
              <select id="saleAddon" class="w-full border border-slate-200 rounded-lg px-2.5 py-2 text-xs bg-white">
                <option value="">Ninguna</option>
                <option>3 Gomas Extra</option><option>1 Candy Extra</option><option>1 Bandera Extra</option>
                <option>1 Sandia Extra</option><option>1 Bombon Extra</option><option>1 Cucharada Perlas Extra</option>
              </select>
            </div>
          </div>
          <button onclick="submitSale()" class="w-full bg-teal-600 hover:bg-teal-700 transition text-white text-xs font-semibold py-2.5 rounded-lg shadow-sm">
            Confirmar Venta
          </button>
        </div>

        <div class="lg:col-span-2 card p-6">
          <h3 class="text-sm font-bold text-slate-800 mb-1">Tabla de Precios & Reglas Comerciales Vigentes</h3>
          <p class="text-xs text-slate-400 mb-4">Promoción 2x válida Lunes, Martes y Miércoles exclusivamente en presentación Con Licor.</p>
          <div class="overflow-x-auto">
            <table class="w-full text-left text-xs border-collapse">
              <thead>
                <tr class="bg-slate-50 border-y border-slate-200 text-slate-500 uppercase text-[11px]">
                  <th class="py-2.5 px-3">Tamaño</th>
                  <th class="py-2.5 px-3">Con Licor (Unidad)</th>
                  <th class="py-2.5 px-3 text-teal-700">Promo 2x L-M-X (Pareja)</th>
                  <th class="py-2.5 px-3">Sin Licor (Unidad)</th>
                  <th class="py-2.5 px-3">Receta Base Incluida</th>
                </tr>
              </thead>
              <tbody class="divide-y divide-slate-100">
                <tr><td class="py-2.5 px-3 font-bold">8 oz</td><td class="py-2.5 px-3">$8.000</td><td class="py-2.5 px-3 font-semibold text-teal-700">$12.000</td><td class="py-2.5 px-3">$6.000</td><td class="py-2.5 px-3 text-slate-500">1 cda Xballs, 2 Gomas, 1 Bombón</td></tr>
                <tr><td class="py-2.5 px-3 font-bold">12 oz</td><td class="py-2.5 px-3">$12.000</td><td class="py-2.5 px-3 font-semibold text-teal-700">$18.000</td><td class="py-2.5 px-3">$9.000</td><td class="py-2.5 px-3 text-slate-500">1 cda Xballs, 3 Gomas, 1 Bombón</td></tr>
                <tr><td class="py-2.5 px-3 font-bold">16 oz</td><td class="py-2.5 px-3">$16.000</td><td class="py-2.5 px-3 font-semibold text-teal-700">$24.000</td><td class="py-2.5 px-3">$12.000</td><td class="py-2.5 px-3 text-slate-500">1 cda Xballs, 4 Gomas, 1 Candy</td></tr>
                <tr><td class="py-2.5 px-3 font-bold">20 oz</td><td class="py-2.5 px-3">$20.000</td><td class="py-2.5 px-3 font-semibold text-teal-700">$30.000</td><td class="py-2.5 px-3">$15.000</td><td class="py-2.5 px-3 text-slate-500">1.5 cda Xballs, 4 Gomas, 1 Candy, 1 Bandera</td></tr>
                <tr><td class="py-2.5 px-3 font-bold">24 oz</td><td class="py-2.5 px-3">$24.000</td><td class="py-2.5 px-3 font-semibold text-teal-700">$36.000</td><td class="py-2.5 px-3">$18.000</td><td class="py-2.5 px-3 text-slate-500">2 cda Xballs, 5 Gomas, 1 Candy, 1 Bandera, 1 Sandía</td></tr>
                <tr><td class="py-2.5 px-3 font-bold">32 oz</td><td class="py-2.5 px-3">$32.000</td><td class="py-2.5 px-3 font-semibold text-teal-700">$48.000</td><td class="py-2.5 px-3">$24.000</td><td class="py-2.5 px-3 text-slate-500">2 cda Xballs, 5 Gomas, 1 Candy, 1 Bandera, 1 Sandía</td></tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>

      <!-- VIEW 4: WAREHOUSE INVOICES & DISPATCHES -->
      <div id="view-warehouse" class="hidden grid grid-cols-1 lg:grid-cols-2 gap-6">
        <div class="card p-6 space-y-3.5">
          <div class="border-b border-slate-100 pb-3">
            <h3 class="text-sm font-bold text-navy-800">Ingreso Manual de Factura (Entrada a Bodega)</h3>
            <p class="text-xs text-slate-400">Sin Licor calcula automáticamente 30% menos sobre el costo de bolsa Con Licor.</p>
          </div>
          <input id="invNum" type="text" placeholder="N° Factura (ej. FAC-3050)" class="w-full border border-slate-200 rounded-lg px-3 py-2 text-xs" />
          <div class="grid grid-cols-2 gap-3">
            <input id="invDate" type="date" value="2026-12-15" class="border border-slate-200 rounded-lg px-2.5 py-2 text-xs" />
            <select id="invBuyer" class="border border-slate-200 rounded-lg px-2.5 py-2 text-xs bg-white">
              <option>Cabecera</option><option>Cañaveral</option><option>Cuadra Play</option>
            </select>
          </div>
          <select id="invSupply" class="w-full border border-slate-200 rounded-lg px-3 py-2 text-xs bg-white">
            <option>Liquido para granizados</option><option>Gomas</option><option>Xballs</option>
            <option>Candys</option><option>Banderas</option><option>Sandias</option><option>Bombones</option>
          </select>
          <div class="grid grid-cols-2 gap-3">
            <select id="invVar" class="border border-slate-200 rounded-lg px-2.5 py-2 text-xs bg-white">
              <option>Con Licor</option><option>Sin Licor</option><option>N/A</option>
            </select>
            <input id="invQty" type="number" value="10" min="1" placeholder="Cajas/Paq" class="border border-slate-200 rounded-lg px-2.5 py-2 text-xs" />
          </div>
          <div class="grid grid-cols-2 gap-3">
            <input id="invBagCost" type="number" value="50000" min="40000" max="60000" step="1000" title="Costo bolsa Con Licor" class="border border-slate-200 rounded-lg px-2.5 py-2 text-xs" />
            <input id="invExp" type="date" value="2027-02-15" title="Fecha Vencimiento" class="border border-slate-200 rounded-lg px-2.5 py-2 text-xs" />
          </div>
          <button onclick="submitInvoice()" class="w-full bg-navy-800 hover:bg-navy-900 transition text-white text-xs font-semibold py-2.5 rounded-lg">
            Guardar Factura en Bodega Central
          </button>
        </div>

        <div class="card p-6 space-y-3.5">
          <div class="border-b border-slate-100 pb-3">
            <h3 class="text-sm font-bold text-slate-800">Despacho FEFO hacia Punto de Venta</h3>
            <p class="text-xs text-slate-400">Descuenta automáticamente de los lotes más próximos a vencer.</p>
          </div>
          <div class="grid grid-cols-2 gap-3">
            <input id="dispDate" type="date" value="2026-12-15" class="border border-slate-200 rounded-lg px-2.5 py-2 text-xs" />
            <select id="dispDest" class="border border-slate-200 rounded-lg px-2.5 py-2 text-xs bg-white">
              <option>Cabecera</option><option>Cañaveral</option><option>Cuadra Play</option>
            </select>
          </div>
          <select id="dispSup" class="w-full border border-slate-200 rounded-lg px-3 py-2 text-xs bg-white">
            <option>Liquido para granizados</option><option>Gomas</option><option>Xballs</option>
            <option>Candys</option><option>Banderas</option><option>Sandias</option><option>Bombones</option>
          </select>
          <div class="grid grid-cols-2 gap-3">
            <select id="dispVar" class="border border-slate-200 rounded-lg px-2.5 py-2 text-xs bg-white">
              <option>Con Licor</option><option>Sin Licor</option><option>N/A</option>
            </select>
            <input id="dispQty" type="number" value="2" min="1" class="border border-slate-200 rounded-lg px-2.5 py-2 text-xs" />
          </div>
          <button onclick="submitDispatch()" class="w-full bg-slate-800 hover:bg-slate-900 transition text-white text-xs font-semibold py-2.5 rounded-lg">
            Ejecutar Despacho FEFO
          </button>
        </div>
      </div>

      <!-- VIEW 5: WASTE & SHRINKAGE -->
      <div id="view-waste" class="hidden grid grid-cols-1 lg:grid-cols-3 gap-6">
        <div class="card p-6 space-y-3.5">
          <div class="border-b border-slate-100 pb-3">
            <h3 class="text-sm font-bold text-rose-700">Registrar Baja por Vencimiento o Daño</h3>
            <p class="text-xs text-slate-400">Descuenta inventario y resta el costo de la utilidad neta.</p>
          </div>
          <div class="grid grid-cols-2 gap-3">
            <input id="wasteDate" type="date" value="2026-12-15" class="border border-slate-200 rounded-lg px-2.5 py-2 text-xs" />
            <select id="wasteLoc" class="border border-slate-200 rounded-lg px-2.5 py-2 text-xs bg-white">
              <option>Bodega Central</option><option>Cabecera</option><option>Cañaveral</option><option>Cuadra Play</option>
            </select>
          </div>
          <select id="wasteSup" class="w-full border border-slate-200 rounded-lg px-3 py-2 text-xs bg-white">
            <option>Liquido para granizados</option><option>Gomas</option><option>Xballs</option>
            <option>Candys</option><option>Banderas</option><option>Sandias</option><option>Bombones</option>
          </select>
          <div class="grid grid-cols-2 gap-3">
            <select id="wasteVar" class="border border-slate-200 rounded-lg px-2.5 py-2 text-xs bg-white">
              <option>Con Licor</option><option>Sin Licor</option><option>N/A</option>
            </select>
            <input id="wasteQty" type="number" value="1" step="0.25" min="0.25" class="border border-slate-200 rounded-lg px-2.5 py-2 text-xs" />
          </div>
          <select id="wasteReason" class="w-full border border-slate-200 rounded-lg px-3 py-2 text-xs bg-white">
            <option>Vencimiento</option><option>Daño en Bodega</option><option>Daño en Punto</option>
          </select>
          <button onclick="submitWaste()" class="w-full bg-rose-600 hover:bg-rose-700 transition text-white text-xs font-semibold py-2.5 rounded-lg">
            Confirmar Baja de Inventario
          </button>
        </div>

        <div class="lg:col-span-2 card p-6 overflow-x-auto">
          <h3 class="text-sm font-bold text-slate-800 mb-3">Historial de Mermas & Pérdidas Contabilizadas</h3>
          <table class="w-full text-left text-xs border-collapse">
            <thead>
              <tr class="border-b border-slate-200 text-[11px] text-slate-400 uppercase">
                <th class="py-2.5 px-2">Fecha</th>
                <th class="py-2.5 px-2">Ubicación</th>
                <th class="py-2.5 px-2">Insumo</th>
                <th class="py-2.5 px-2 text-right">Cant.</th>
                <th class="py-2.5 px-2 text-right">Pérdida COP</th>
                <th class="py-2.5 px-2">Motivo / Trazabilidad</th>
              </tr>
            </thead>
            <tbody id="wasteTable" class="divide-y divide-slate-100"></tbody>
          </table>
        </div>
      </div>

    </main>
  </div>

  <script>
    let locChart, sizeChart;
    const fmtCOP = (n) => '$' + Math.round(n).toLocaleString('es-CO');

    const titles = {
      overview: 'Resumen Ejecutivo & Rentabilidad',
      inventory: 'Inventario Vivo & Trazabilidad FEFO',
      pos: 'Punto de Venta & Promociones L-M-X',
      warehouse: 'Bodega Central, Facturas & Despachos',
      waste: 'Control de Mermas & Vencimientos'
    };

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
      t.className = `fixed bottom-5 right-5 z-50 max-w-md rounded-xl shadow-2xl border px-4 py-3 text-xs font-semibold flex items-center gap-2.5 ${
        isError ? 'bg-rose-950 text-rose-100 border-rose-700' : 'bg-navy-950 text-teal-200 border-teal-600/50'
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

      document.getElementById('alertCounter').innerText = `${data.alerts.length} activas`;
      document.getElementById('alertsBox').innerHTML = data.alerts.length === 0
        ? '<div class="col-span-2 p-3 bg-emerald-50 text-emerald-700 rounded-lg border border-emerald-200 font-medium">Todo en orden: stock y fechas de vencimiento dentro de parámetros.</div>'
        : data.alerts.map(a => `
            <div class="p-2.5 rounded-lg border flex items-start gap-2 ${
              a.level === 'danger' ? 'bg-rose-50 text-rose-800 border-rose-200' : 'bg-amber-50 text-amber-900 border-amber-200'
            }">
              <span>${a.level === 'danger' ? '🔴' : '🟡'}</span>
              <span>${a.message}</span>
            </div>
          `).join('');

      document.getElementById('quotasBox').innerHTML = data.profit_by_location.map(l => {
        const pct = Math.min(100, Math.round((l.total_drinks_sold / (l.monthly_box_quota * 110)) * 100));
        return `
          <div>
            <div class="flex justify-between font-semibold text-slate-700 mb-1">
              <span>${l.location_name}</span>
              <span class="text-teal-700">${l.monthly_box_quota} cajas/mes</span>
            </div>
            <div class="w-full bg-slate-100 rounded-full h-2">
              <div class="bg-teal-600 h-2 rounded-full" style="width: ${pct}%"></div>
            </div>
          </div>
        `;
      }).join('');

      document.getElementById('bodegaTable').innerHTML = data.bodega_stock.map(r => `
        <tr class="hover:bg-slate-50">
          <td class="py-2.5 px-2 font-semibold text-slate-800">${r.supply_name}</td>
          <td class="py-2.5 px-2"><span class="px-2 py-0.5 rounded-full text-[10px] font-semibold bg-slate-100 text-slate-700">${r.drink_variant}</span></td>
          <td class="py-2.5 px-2 text-right">${r.purchased_qty}</td>
          <td class="py-2.5 px-2 text-right">${r.dispatched_qty}</td>
          <td class="py-2.5 px-2 text-right font-bold ${r.stock_actual_bodega <= r.min_stock_alert ? 'text-rose-600' : 'text-teal-700'}">${r.stock_actual_bodega}</td>
        </tr>
      `).join('');

      document.getElementById('pointsTable').innerHTML = data.points_stock.map(p => `
        <tr class="hover:bg-slate-50">
          <td class="py-2.5 px-2 font-semibold text-navy-800">${p.destination}</td>
          <td class="py-2.5 px-2">${p.supply_name}</td>
          <td class="py-2.5 px-2 text-slate-500">${p.drink_variant}</td>
          <td class="py-2.5 px-2 text-right font-bold text-teal-700">${p.stock_actual_punto}</td>
        </tr>
      `).join('');

      document.getElementById('dispatchTable').innerHTML = data.recent_dispatches.map(d => `
        <tr class="hover:bg-slate-50">
          <td class="py-2.5 px-2 text-slate-500">${d.movement_date}</td>
          <td class="py-2.5 px-2 font-semibold text-navy-800">${d.destination}</td>
          <td class="py-2.5 px-2">${d.supply_name} (${d.drink_variant})</td>
          <td class="py-2.5 px-2 text-right font-bold">${d.dispatched_purchase_qty}</td>
          <td class="py-2.5 px-2 text-[11px] text-slate-500">${d.source_invoices_trace || '-'}</td>
        </tr>
      `).join('');

      document.getElementById('wasteTable').innerHTML = data.recent_waste.map(w => `
        <tr class="hover:bg-slate-50">
          <td class="py-2.5 px-2 text-slate-500">${w.waste_date}</td>
          <td class="py-2.5 px-2 font-semibold">${w.location_name}</td>
          <td class="py-2.5 px-2">${w.supply_name} (${w.drink_variant})</td>
          <td class="py-2.5 px-2 text-right">${w.removed_purchase_qty}</td>
          <td class="py-2.5 px-2 text-right font-bold text-rose-600">${fmtCOP(w.total_loss_cop)}</td>
          <td class="py-2.5 px-2 text-[11px] text-slate-500">${w.reason}</td>
        </tr>
      `).join('');

      if (locChart) locChart.destroy();
      locChart = new Chart(document.getElementById('chartLocations'), {
        type: 'bar',
        data: {
          labels: data.profit_by_location.map(x => x.location_name),
          datasets: [
            { label: 'Ingresos Brutos', data: data.profit_by_location.map(x => x.total_revenue_cop), backgroundColor: '#0F2942', borderRadius: 6 },
            { label: 'Utilidad Neta Real', data: data.profit_by_location.map(x => x.net_profit_after_waste_cop), backgroundColor: '#0D9488', borderRadius: 6 }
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
            { label: 'Con Licor', data: licorData, backgroundColor: '#163B5E', borderRadius: 6 },
            { label: 'Sin Licor', data: sinData, backgroundColor: '#38BDF8', borderRadius: 6 }
          ]
        },
        options: { responsive: true, plugins: { legend: { position: 'bottom' } } }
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
        movement_date: document.getElementById('dispDate').value,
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
      await handleApiResponse(res, out => `Baja registrada · Pérdida: ${fmtCOP(out.total_loss_cop)} COP`);
    }

    loadDashboard();
  </script>
</body>
</html>
"""
