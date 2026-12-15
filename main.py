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
  <title>Warehouse Operations & FEFO Dispatch Dashboard</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
</head>
<body class="bg-slate-50 text-slate-800 font-sans">
  <header class="bg-[#0F2942] text-white px-6 py-4 shadow-md flex flex-wrap justify-between items-center gap-4">
    <div>
      <h1 class="text-xl font-bold tracking-tight">📦 Warehouse Operations, FEFO Dispatch & Granizados BI</h1>
      <p class="text-xs text-teal-300">FastAPI + SQLite FEFO | Bodega Central → Cabecera · Cañaveral · Cuadra Play</p>
    </div>
    <div class="flex items-center gap-3">
      <select id="locFilter" onchange="loadDashboard()" class="bg-slate-800 text-white text-sm rounded px-3 py-2 border border-slate-600">
        <option value="ALL">Todas las Sedes</option>
        <option value="Cabecera">Cabecera (110 cajas/mes)</option>
        <option value="Cañaveral">Cañaveral (109 cajas/mes)</option>
        <option value="Cuadra Play">Cuadra Play (111 cajas/mes)</option>
      </select>
      <a href="/api/export-excel" class="bg-teal-600 hover:bg-teal-500 text-white text-sm font-semibold px-4 py-2 rounded shadow">
        📥 Exportar Excel (6 Hojas)
      </a>
      <a href="/docs" target="_blank" class="bg-slate-700 hover:bg-slate-600 text-xs px-3 py-2 rounded">
        Swagger API
      </a>
    </div>
  </header>

  <main class="max-w-7xl mx-auto p-6 space-y-6">
    <!-- KPIs -->
    <section class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-5 gap-4">
      <div class="bg-white p-4 rounded-lg shadow-sm border-l-4 border-[#0F2942]">
        <p class="text-xs text-slate-500 uppercase font-semibold">Ingresos Totales</p>
        <p id="kpiRev" class="text-xl font-bold text-slate-900 mt-1">$0</p>
      </div>
      <div class="bg-white p-4 rounded-lg shadow-sm border-l-4 border-slate-400">
        <p class="text-xs text-slate-500 uppercase font-semibold">Costo Insumos (COGS)</p>
        <p id="kpiCogs" class="text-xl font-bold text-slate-700 mt-1">$0</p>
      </div>
      <div class="bg-white p-4 rounded-lg shadow-sm border-l-4 border-rose-500">
        <p class="text-xs text-slate-500 uppercase font-semibold">Pérdidas Vencimiento/Daño</p>
        <p id="kpiWaste" class="text-xl font-bold text-rose-600 mt-1">$0</p>
      </div>
      <div class="bg-white p-4 rounded-lg shadow-sm border-l-4 border-teal-500">
        <p class="text-xs text-slate-500 uppercase font-semibold">Ganancia Neta Real</p>
        <p id="kpiNet" class="text-xl font-bold text-teal-700 mt-1">$0</p>
      </div>
      <div class="bg-white p-4 rounded-lg shadow-sm border-l-4 border-sky-500">
        <p class="text-xs text-slate-500 uppercase font-semibold">Vasos Vendidos</p>
        <p id="kpiDrinks" class="text-xl font-bold text-sky-700 mt-1">0</p>
      </div>
    </section>

    <!-- Alertas -->
    <section class="bg-white p-4 rounded-lg shadow-sm">
      <h2 class="text-sm font-bold uppercase text-slate-600 mb-3">🚨 Centro de Alertas Activas (Stock Mínimo y Lotes FEFO Próximos a Vencer)</h2>
      <div id="alertsBox" class="grid grid-cols-1 md:grid-cols-2 gap-2 text-xs"></div>
    </section>

    <!-- Gráficos -->
    <section class="grid grid-cols-1 lg:grid-cols-2 gap-6">
      <div class="bg-white p-4 rounded-lg shadow-sm">
        <h3 class="text-sm font-bold text-slate-700 mb-2">Rentabilidad Financiera por Sede (COP)</h3>
        <canvas id="chartLocations" height="160"></canvas>
      </div>
      <div class="bg-white p-4 rounded-lg shadow-sm">
        <h3 class="text-sm font-bold text-slate-700 mb-2">Ganancia Neta por Tamaño de Vaso (Con vs Sin Licor)</h3>
        <canvas id="chartSizes" height="160"></canvas>
      </div>
    </section>

    <!-- Formularios Operativos -->
    <section class="grid grid-cols-1 lg:grid-cols-3 gap-6">
      <!-- 1. Facturas -->
      <div class="bg-white p-5 rounded-lg shadow-sm space-y-3">
        <h3 class="font-bold text-[#0F2942] border-b pb-2">🧾 1. Ingreso Manual de Factura</h3>
        <input id="invNum" type="text" placeholder="N° Factura (ej. FAC-3050)" class="w-full border rounded px-3 py-1.5 text-sm" />
        <div class="grid grid-cols-2 gap-2">
          <input id="invDate" type="date" value="2026-12-14" class="border rounded px-2 py-1.5 text-sm" />
          <select id="invBuyer" class="border rounded px-2 py-1.5 text-sm">
            <option>Cabecera</option><option>Cañaveral</option><option>Cuadra Play</option>
          </select>
        </div>
        <select id="invSupply" class="w-full border rounded px-3 py-1.5 text-sm">
          <option>Liquido para granizados</option><option>Gomas</option><option>Xballs</option>
          <option>Candys</option><option>Banderas</option><option>Sandias</option><option>Bombones</option>
        </select>
        <div class="grid grid-cols-2 gap-2">
          <select id="invVar" class="border rounded px-2 py-1.5 text-sm">
            <option>Con Licor</option><option>Sin Licor</option><option>N/A</option>
          </select>
          <input id="invQty" type="number" value="10" min="1" placeholder="Cajas/Paq" class="border rounded px-2 py-1.5 text-sm" />
        </div>
        <div class="grid grid-cols-2 gap-2">
          <input id="invBagCost" type="number" value="50000" min="40000" max="60000" step="1000" title="Costo bolsa Con Licor (40k-60k)" class="border rounded px-2 py-1.5 text-sm" />
          <input id="invExp" type="date" value="2027-01-30" title="Fecha Vencimiento" class="border rounded px-2 py-1.5 text-sm" />
        </div>
        <button onclick="submitInvoice()" class="w-full bg-[#0F2942] hover:bg-slate-800 text-white text-sm font-semibold py-2 rounded">
          Guardar Factura en Bodega
        </button>
      </div>

      <!-- 2. Ventas y Despachos FEFO -->
      <div class="bg-white p-5 rounded-lg shadow-sm space-y-3">
        <h3 class="font-bold text-teal-700 border-b pb-2">🍹 2. Venta en Punto (Promo 2x L-M-X)</h3>
        <div class="grid grid-cols-2 gap-2">
          <input id="saleDate" type="date" value="2026-12-14" class="border rounded px-2 py-1.5 text-sm" />
          <select id="saleLoc" class="border rounded px-2 py-1.5 text-sm">
            <option>Cabecera</option><option>Cañaveral</option><option>Cuadra Play</option>
          </select>
        </div>
        <div class="grid grid-cols-2 gap-2">
          <select id="saleSize" class="border rounded px-2 py-1.5 text-sm">
            <option>8oz</option><option>12oz</option><option selected>16oz</option>
            <option>20oz</option><option>24oz</option><option>32oz</option>
          </select>
          <select id="saleType" class="border rounded px-2 py-1.5 text-sm">
            <option>Con Licor</option><option>Sin Licor</option>
          </select>
        </div>
        <div class="grid grid-cols-2 gap-2">
          <input id="saleUnits" type="number" value="2" min="1" class="border rounded px-2 py-1.5 text-sm" />
          <select id="saleAddon" class="border rounded px-2 py-1.5 text-sm">
            <option value="">Sin Adición</option>
            <option>3 Gomas Extra</option><option>1 Candy Extra</option><option>1 Bandera Extra</option>
            <option>1 Sandia Extra</option><option>1 Bombon Extra</option><option>1 Cucharada Perlas Extra</option>
          </select>
        </div>
        <button onclick="submitSale()" class="w-full bg-teal-600 hover:bg-teal-500 text-white text-sm font-semibold py-2 rounded">
          Registrar Venta
        </button>

        <h4 class="font-bold text-xs uppercase text-slate-500 pt-2 border-t">🚚 Despacho FEFO Bodega → Punto</h4>
        <div class="grid grid-cols-2 gap-1">
          <select id="dispDest" class="border rounded px-1 py-1 text-xs"><option>Cabecera</option><option>Cañaveral</option><option>Cuadra Play</option></select>
          <select id="dispSup" class="border rounded px-1 py-1 text-xs"><option>Liquido para granizados</option><option>Gomas</option><option>Xballs</option><option>Candys</option><option>Banderas</option><option>Sandias</option><option>Bombones</option></select>
        </div>
        <div class="grid grid-cols-2 gap-1">
          <select id="dispVar" class="border rounded px-1 py-1 text-xs"><option>Con Licor</option><option>Sin Licor</option><option>N/A</option></select>
          <input id="dispQty" type="number" value="2" min="1" class="border rounded px-1 py-1 text-xs" />
        </div>
        <button onclick="submitDispatch()" class="w-full bg-slate-700 hover:bg-slate-600 text-white text-xs font-semibold py-1.5 rounded">
          Enviar con Trazabilidad FEFO
        </button>
      </div>

      <!-- 3. Retiros por Vencimiento / Daño -->
      <div class="bg-white p-5 rounded-lg shadow-sm space-y-3">
        <h3 class="font-bold text-rose-700 border-b pb-2">⚠️ 3. Retiro por Vencimiento o Daño</h3>
        <div class="grid grid-cols-2 gap-2">
          <input id="wasteDate" type="date" value="2026-12-14" class="border rounded px-2 py-1.5 text-sm" />
          <select id="wasteLoc" class="border rounded px-2 py-1.5 text-sm">
            <option>Bodega Central</option><option>Cabecera</option><option>Cañaveral</option><option>Cuadra Play</option>
          </select>
        </div>
        <select id="wasteSup" class="w-full border rounded px-3 py-1.5 text-sm">
          <option>Liquido para granizados</option><option>Gomas</option><option>Xballs</option>
          <option>Candys</option><option>Banderas</option><option>Sandias</option><option>Bombones</option>
        </select>
        <div class="grid grid-cols-2 gap-2">
          <select id="wasteVar" class="border rounded px-2 py-1.5 text-sm">
            <option>Con Licor</option><option>Sin Licor</option><option>N/A</option>
          </select>
          <input id="wasteQty" type="number" value="1" step="0.25" min="0.25" class="border rounded px-2 py-1.5 text-sm" />
        </div>
        <select id="wasteReason" class="w-full border rounded px-3 py-1.5 text-sm">
          <option>Vencimiento</option><option>Daño en Bodega</option><option>Daño en Punto</option>
        </select>
        <button onclick="submitWaste()" class="w-full bg-rose-600 hover:bg-rose-500 text-white text-sm font-semibold py-2 rounded">
          Confirmar Baja de Inventario
        </button>
      </div>
    </section>

    <!-- Tablas de Inventario -->
    <section class="grid grid-cols-1 lg:grid-cols-2 gap-6">
      <div class="bg-white p-5 rounded-lg shadow-sm overflow-x-auto">
        <h3 class="font-bold text-slate-800 mb-3">📋 Inventario Bodega Central (Saldos FEFO)</h3>
        <table class="w-full text-left text-xs border-collapse">
          <thead>
            <tr class="bg-slate-100 text-slate-600 uppercase">
              <th class="p-2">Insumo</th><th class="p-2">Variante</th><th class="p-2">Comprado</th>
              <th class="p-2">Despachado</th><th class="p-2">Merma</th><th class="p-2">Disponible</th>
            </tr>
          </thead>
          <tbody id="bodegaTable" class="divide-y"></tbody>
        </table>
      </div>

      <div class="bg-white p-5 rounded-lg shadow-sm overflow-x-auto">
        <h3 class="font-bold text-slate-800 mb-3">🚚 Últimos Despachos y Lotes FEFO Descontados</h3>
        <table class="w-full text-left text-xs border-collapse">
          <thead>
            <tr class="bg-slate-100 text-slate-600 uppercase">
              <th class="p-2">Fecha</th><th class="p-2">Destino</th><th class="p-2">Insumo</th>
              <th class="p-2">Cant.</th><th class="p-2">Trazabilidad Lote FEFO</th>
            </tr>
          </thead>
          <tbody id="dispatchTable" class="divide-y"></tbody>
        </table>
      </div>
    </section>
  </main>

  <script>
    let locChart, sizeChart;
    const fmtCOP = (n) => '$' + Math.round(n).toLocaleString('es-CO') + ' COP';

    async function loadDashboard() {
      const loc = document.getElementById('locFilter').value;
      const res = await fetch(`/api/dashboard?location=${encodeURIComponent(loc)}`);
      const data = await res.json();

      document.getElementById('kpiRev').innerText = fmtCOP(data.kpis.total_revenue_cop);
      document.getElementById('kpiCogs').innerText = fmtCOP(data.kpis.total_cogs_cop);
      document.getElementById('kpiWaste').innerText = fmtCOP(data.kpis.waste_loss_cop);
      document.getElementById('kpiNet').innerText = fmtCOP(data.kpis.net_profit_cop);
      document.getElementById('kpiDrinks').innerText = data.kpis.total_drinks.toLocaleString('es-CO');

      const alertsBox = document.getElementById('alertsBox');
      alertsBox.innerHTML = data.alerts.length === 0
        ? '<div class="p-2 bg-emerald-50 text-emerald-700 rounded">✅ Sin alertas críticas activas.</div>'
        : data.alerts.map(a => `<div class="p-2 rounded ${a.level === 'danger' ? 'bg-rose-50 text-rose-700 border border-rose-200' : 'bg-amber-50 text-amber-800 border border-amber-200'}">${a.message}</div>`).join('');

      document.getElementById('bodegaTable').innerHTML = data.bodega_stock.map(r => `
        <tr>
          <td class="p-2 font-semibold">${r.supply_name}</td>
          <td class="p-2">${r.drink_variant}</td>
          <td class="p-2">${r.purchased_qty}</td>
          <td class="p-2">${r.dispatched_qty}</td>
          <td class="p-2 text-rose-600">${r.wasted_qty}</td>
          <td class="p-2 font-bold text-teal-700">${r.stock_actual_bodega}</td>
        </tr>
      `).join('');

      document.getElementById('dispatchTable').innerHTML = data.recent_dispatches.map(d => `
        <tr>
          <td class="p-2">${d.movement_date}</td>
          <td class="p-2 font-semibold">${d.destination}</td>
          <td class="p-2">${d.supply_name} (${d.drink_variant})</td>
          <td class="p-2 font-bold">${d.dispatched_purchase_qty}</td>
          <td class="p-2 text-slate-600">${d.source_invoices_trace || '-'}</td>
        </tr>
      `).join('');

      if (locChart) locChart.destroy();
      locChart = new Chart(document.getElementById('chartLocations'), {
        type: 'bar',
        data: {
          labels: data.profit_by_location.map(x => x.location_name),
          datasets: [
            { label: 'Ingresos', data: data.profit_by_location.map(x => x.total_revenue_cop), backgroundColor: '#0F2942' },
            { label: 'Ganancia Neta Real', data: data.profit_by_location.map(x => x.net_profit_after_waste_cop), backgroundColor: '#0D9488' }
          ]
        }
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
            { label: 'Con Licor', data: licorData, backgroundColor: '#0F2942' },
            { label: 'Sin Licor', data: sinData, backgroundColor: '#38BDF8' }
          ]
        }
      });
    }

    async function handleApiResponse(res, successFormatter) {
      const out = await res.json();
      if (!res.ok) {
        alert('❌ Error: ' + (out.detail || 'Operación rechazada'));
        return;
      }
      alert(successFormatter(out));
      loadDashboard();
    }

    async function submitInvoice() {
      const payload = {
        invoice_number: document.getElementById('invNum').value || 'FAC-' + Date.now(),
        invoice_date: document.getElementById('invDate').value,
        buyer_location: document.getElementById('invBuyer').value,
        supply_name: document.getElementById('invSupply').value,
        drink_variant: document.getElementById('invVar').value,
        purchase_qty: parseFloat(document.getElementById('invQty').value),
        bag_cost_licor: parseInt(document.getElementById('invBagCost').value),
        expiration_date: document.getElementById('invExp').value
      };
      const res = await fetch('/api/invoices', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload) });
      await handleApiResponse(res, out => '✅ Factura guardada. Total: ' + fmtCOP(out.total_cost_cop));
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
      await handleApiResponse(res, out => `✅ Venta registrada${out.promo_applied ? ' (Promo 2x L-M-X)' : ''}. Ganancia neta: ${fmtCOP(out.net_profit_cop)}`);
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
      await handleApiResponse(res, out => '✅ Despacho FEFO exitoso. Lotes descontados: ' + out.fefo_trace);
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
      await handleApiResponse(res, out => '✅ Baja registrada. Pérdida: ' + fmtCOP(out.total_loss_cop));
    }

    loadDashboard();
  </script>
</body>
</html>
"""
