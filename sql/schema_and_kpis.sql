-- ============================================================================
-- WAREHOUSE OPERATIONS, DISPATCH & GRANIZADOS PROFITABILITY SCHEMA (SQLite)
-- ============================================================================

CREATE TABLE IF NOT EXISTS locations (
    location_id INTEGER PRIMARY KEY AUTOINCREMENT,
    location_name TEXT NOT NULL UNIQUE,
    monthly_box_quota INTEGER NOT NULL,
    zone_type TEXT NOT NULL
);

-- Catálogo de insumos con factor de conversión a unidades de consumo (onzas, unidades o cucharadas)
CREATE TABLE IF NOT EXISTS supplies (
    supply_id INTEGER PRIMARY KEY AUTOINCREMENT,
    supply_name TEXT NOT NULL UNIQUE,
    category TEXT NOT NULL,                  -- 'Base Liquido', 'Topping'
    purchase_unit TEXT NOT NULL,             -- 'Caja (4 bolsas x 6L)', 'Bolsa Trolli 1kg (~165 und)', etc.
    consumption_unit TEXT NOT NULL,          -- 'oz_servidas', 'unidades', 'cucharadas'
    yield_per_purchase_unit REAL NOT NULL,   -- 4 bolsas * 223.17 oz (+10% expansión al congelar) = 892.69 oz/caja
    default_purchase_cost_cop INTEGER NOT NULL,
    min_stock_alert REAL NOT NULL
);

-- Lista de precios de venta al público (Regular y Promo 2x L-M-X)
CREATE TABLE IF NOT EXISTS product_pricing (
    pricing_id INTEGER PRIMARY KEY AUTOINCREMENT,
    size_oz TEXT NOT NULL,
    size_volume_oz REAL NOT NULL,
    drink_type TEXT NOT NULL,                -- 'Con Licor', 'Sin Licor'
    regular_unit_price_cop INTEGER NOT NULL,
    promo_2x_pair_price_cop INTEGER,         -- Aplica Lunes, Martes y Miércoles para 'Con Licor'
    UNIQUE(size_oz, drink_type)
);

-- Receta estándar (Bill of Materials) incluida en cada vaso vendido
CREATE TABLE IF NOT EXISTS drink_recipes (
    recipe_id INTEGER PRIMARY KEY AUTOINCREMENT,
    size_oz TEXT NOT NULL,
    supply_name TEXT NOT NULL,
    qty_per_drink REAL NOT NULL,
    UNIQUE(size_oz, supply_name)
);

-- Precios de venta al público por adición extra
CREATE TABLE IF NOT EXISTS addon_prices (
    addon_name TEXT PRIMARY KEY,
    supply_name TEXT NOT NULL,
    qty_consumption_units REAL NOT NULL,
    addon_sale_price_cop INTEGER NOT NULL
);

-- 1. Entradas de inventario a Bodega Central (Facturas de compra)
CREATE TABLE IF NOT EXISTS purchase_invoices (
    invoice_id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_number TEXT NOT NULL,
    invoice_date TEXT NOT NULL,
    buyer_location TEXT NOT NULL,            -- Sede que financia/compra hacia Bodega Central
    supply_name TEXT NOT NULL,
    drink_variant TEXT DEFAULT 'N/A',        -- 'Con Licor', 'Sin Licor', 'N/A'
    purchase_qty INTEGER NOT NULL,           -- Número de cajas o paquetes comprados
    unit_cost_cop INTEGER NOT NULL,          -- Para líquido: costo por bolsa ($40k-$60k o -30%) * 4 bolsas/caja
    total_cost_cop INTEGER NOT NULL,
    expiration_date TEXT NOT NULL
);

-- 2. Salidas / Despachos desde Bodega Central hacia cada punto de venta
CREATE TABLE IF NOT EXISTS dispatch_movements (
    movement_id INTEGER PRIMARY KEY AUTOINCREMENT,
    movement_date TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'Bodega Central',
    destination TEXT NOT NULL,               -- 'Cabecera', 'Cañaveral', 'Cuadra Play'
    supply_name TEXT NOT NULL,
    drink_variant TEXT DEFAULT 'N/A',
    dispatched_purchase_qty REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'Entregado'
);

-- 3. Ventas en puntos (descuenta receta + adiciones y calcula utilidad real)
CREATE TABLE IF NOT EXISTS sales_transactions (
    sale_id INTEGER PRIMARY KEY AUTOINCREMENT,
    sale_date TEXT NOT NULL,
    day_of_week TEXT NOT NULL,
    location_name TEXT NOT NULL,
    size_oz TEXT NOT NULL,
    drink_type TEXT NOT NULL,
    units_sold INTEGER NOT NULL,
    is_promo_applied INTEGER NOT NULL,
    addon_revenue_cop INTEGER NOT NULL DEFAULT 0,
    gross_revenue_cop INTEGER NOT NULL,
    cogs_cop INTEGER NOT NULL,
    net_profit_cop INTEGER NOT NULL
);

-- 4. Retiros / Bajas por vencimiento o daño en Bodega o Punto
CREATE TABLE IF NOT EXISTS waste_shrinkage (
    waste_id INTEGER PRIMARY KEY AUTOINCREMENT,
    waste_date TEXT NOT NULL,
    location_name TEXT NOT NULL,             -- 'Bodega Central', 'Cabecera', 'Cañaveral', 'Cuadra Play'
    supply_name TEXT NOT NULL,
    drink_variant TEXT DEFAULT 'N/A',
    removed_purchase_qty REAL NOT NULL,
    unit_cost_cop INTEGER NOT NULL,
    total_loss_cop INTEGER NOT NULL,
    reason TEXT NOT NULL                     -- 'Vencimiento', 'Daño en Bodega', 'Daño en Punto'
);

-- Vista ejecutiva de rentabilidad neta y mermas por punto de venta
CREATE VIEW IF NOT EXISTS vw_location_profitability AS
WITH sales_summary AS (
    SELECT
        location_name,
        SUM(units_sold) AS total_drinks_sold,
        SUM(gross_revenue_cop) AS total_revenue_cop,
        SUM(cogs_cop) AS total_cogs_cop,
        SUM(net_profit_cop) AS gross_margin_cop
    FROM sales_transactions
    GROUP BY location_name
),
waste_summary AS (
    SELECT
        location_name,
        SUM(total_loss_cop) AS waste_loss_cop
    FROM waste_shrinkage
    GROUP BY location_name
)
SELECT
    l.location_name,
    l.monthly_box_quota,
    COALESCE(s.total_drinks_sold, 0) AS total_drinks_sold,
    COALESCE(s.total_revenue_cop, 0) AS total_revenue_cop,
    COALESCE(s.total_cogs_cop, 0) AS total_cogs_cop,
    COALESCE(s.gross_margin_cop, 0) AS gross_margin_cop,
    COALESCE(w.waste_loss_cop, 0) AS waste_loss_cop,
    COALESCE(s.gross_margin_cop, 0) - COALESCE(w.total_waste_loss_cop, 0) AS net_profit_after_waste_cop
FROM locations l
LEFT JOIN sales_summary s ON l.location_name = s.location_name
LEFT JOIN waste_summary w ON l.location_name = w.location_name;
