# 📦 Warehouse Operations, FEFO Dispatch & Granizados ERP

Sistema integral de gestión operativa, control de inventarios **FEFO (*First Expired, First Out*)**, trazabilidad por lotes y modelado financiero en tiempo real para una operación multi-sede de granizados (**Bodega Central → Cabecera, Cañaveral y Cuadra Play**).

🌐 **Aplicación en vivo (Render):** [https://warehouse-dispatch-dashboard.onrender.com](https://warehouse-dispatch-dashboard.onrender.com)  
📚 **Documentación interactiva Swagger UI:** [https://warehouse-dispatch-dashboard.onrender.com/docs](https://warehouse-dispatch-dashboard.onrender.com/docs)

---

## 🎯 Problema de Negocio Resuelto

En operaciones con múltiples puntos de venta abastecidos desde una bodega central, el control manual genera desabastecimientos inesperados, mermas por vencimiento de lotes antiguos y distorsiones en el cálculo de márgenes reales debido a promociones por día de la semana y consumo variable de toppings y empaques.

Este sistema resuelve el ciclo completo **Compra → Bodega FEFO → Despacho → Venta POS (BOM) → Merma → Rentabilidad Neta**:

* **Trazabilidad FEFO estricta:** Cada despacho desde Bodega Central o baja en bodega descuenta automáticamente las cajas/paquetes de las facturas (`purchase_invoices`) con fecha de vencimiento más próxima.
* **Control de saldos exactos y validación de stock positivo:** Bloquea con error controlado (`HTTP 400`) cualquier despacho desde bodega o venta en punto si no existen unidades suficientes de líquido, dulces o vasos térmicos de icopor para completar la receta, mostrando saldos en cajas cerradas y unidades exactas.
* **Cálculo automático de recetas (BOM) y rendimientos físicos:**
  * **Base líquida:** 1 caja (4 bolsas × 6 L) rinde **~892.69 oz servidas** tras aplicar una expansión promedio del **~10 %** al congelarse (`223.17 oz/bolsa`). La presentación *Sin Licor* aplica automáticamente un costo **30 % menor** respecto a *Con Licor*.
  * **Dulces / Toppings:** Descuento exacto por tamaño de vaso (`8oz` a `32oz`) de *Gomas, Xballs, Candys, Banderas, Sandías* y *Bombones*, más adiciones extra.
  * **Vasos (Empaque):** Descuento unitario por tamaño de **Vaso Térmico de Icopor** (`8oz` a `32oz`), abastecido por cajas mayoristas de `500`, `1.000` o `2.000` unidades.
* **Motor de promociones comerciales:** Aplica automáticamente la tarifa **2x de Lunes a Miércoles** en presentaciones *Con Licor* y mantiene tarifas regulares de Jueves a Domingo y en *Sin Licor*.
* **Alertas proactivas y exportación ejecutiva:** Detecta lotes próximos a vencer (≤ 20 días), saldos críticos por sede y exporta un libro **Excel (`.xlsx`) de 6 hojas** listo para auditoría.

---

## 🛠️ Stack Tecnológico

| Capa | Tecnologías |
| :--- | :--- |
| **Backend & API REST** | Python 3.11, FastAPI, Pydantic v2, Uvicorn |
| **Base de Datos & SQL** | SQLite relacional, Vistas SQL (`vw_location_profitability`), CTEs |
| **Procesamiento & Reportes** | Pandas, NumPy, OpenPyXL (exportación multi-hoja `.xlsx`) |
| **Frontend Web (ERP SPA)** | HTML5, CSS3 nativo autocontenido (Grid/Flexbox), JavaScript ES6, Chart.js |
| **Calidad & Despliegue** | Pytest (pruebas unitarias y FEFO), GitHub Actions (CI/CD), Render (`render.yaml`) |

---

## 📂 Estructura del Repositorio

```text
warehouse-dispatch-dashboard/
├── .github/workflows/
│   └── build_warehouse_db.yml   # Pipeline CI: inicializa BD, corre pytest y verifica endpoints
├── data/
│   └── warehouse_operations.db  # Base de datos SQLite generada y verificada
├── sql/
│   └── schema_and_kpis.sql      # Esquema relacional, tablas transaccionales y vistas KPI
├── src/
│   └── init_database.py         # Motor de inicialización, catálogo BOM, cálculos y lógica FEFO
├── tests/
│   └── test_business_logic.py   # Suite pytest (rendimiento congelación, promos L-M-X, FEFO)
├── main.py                      # Servidor FastAPI, endpoints REST y frontend ERP
├── render.yaml                  # Infraestructura como código para despliegue en Render
└── requirements.txt             # Dependencias de Python
```

---

## 🔌 Endpoints Principales de la API REST

| Método | Endpoint | Descripción |
| :--- | :--- | :--- |
| `GET` | `/` | Interfaz web ERP con navegación modular (Resumen Ejecutivo, Inventario FEFO, POS, Bodega y Mermas). |
| `GET` | `/api/dashboard?location=ALL` | Retorna KPIs financieros, alertas activas, saldos exactos en bodega/puntos y series para gráficos. |
| `POST` | `/api/invoices` | Registra facturas de compra en Bodega Central con fecha de vencimiento del lote. |
| `POST` | `/api/dispatches` | Ejecuta despachos hacia sedes descontando lotes en orden FEFO y guardando trazabilidad. |
| `POST` | `/api/sales` | Registra ventas POS validando stock en sede, aplicando promo 2x L-M-X y descontando receta BOM. |
| `POST` | `/api/waste` | Contabiliza retiros por vencimiento o daño y los deduce de la utilidad neta real. |
| `GET` | `/api/export-excel` | Descarga reporte consolidado en Excel (6 hojas: Rentabilidad, Bodega, Puntos, Lotes, Despachos, Mermas). |

---

## 🚀 Ejecución Local

1. **Clonar el repositorio:**
   ```bash
   git clone [https://github.com/ethanddiaz/warehouse-dispatch-dashboard.git](https://github.com/ethanddiaz/warehouse-dispatch-dashboard.git)
   cd warehouse-dispatch-dashboard
   ```

2. **Instalar dependencias:**
   ```bash
   pip install -r requirements.txt
   ```

3. **Inicializar la base de datos SQLite con datos operativos:**
   ```bash
   python src/init_database.py
   ```

4. **Ejecutar pruebas automatizadas (`pytest`):**
   ```bash
   pytest -v
   ```

5. **Levantar el servidor FastAPI:**
   ```bash
   uvicorn main:app --reload
   ```
   Abre `http://127.0.0.1:8000` en tu navegador.
