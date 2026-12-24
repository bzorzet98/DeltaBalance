"""
verify/sync/verify_filas_rechazadas.py

Verifica que la sync no pierda filas al bajarlas (docs/DATA_MODEL_DECISIONS.md
sección 42). Bases temporales y un Supabase falso en memoria
(verify/sync/_fake_supabase.py). Es el caso real: en una base recién pasada a
v5 no aparecían los gastos compartidos nuevos ni tres tarjetas con sus compras.

Cubre:
  - Gastos compartidos subidos por una versión anterior a v5 (sin moneda):
    toman la moneda de su origen — transacción o cuota, también en USD — y,
    si el origen es de otra base, ARS.
  - La moneda supuesta no se escribe en Supabase, no pisa la que el gasto ya
    tenía acá, y se corrige cuando el autor sube la suya.
  - Una moneda desconocida sigue siendo un error: no se adivina.
  - Una tarjeta que baja antes que la cuenta con la que se paga entra igual,
    con su compra y sus cuotas.
  - Una tarjeta cuya cuenta no existe en ningún lado se cuenta como UN error.
  - Una base que ya había dejado esas filas atrás de su marca las recupera en
    la primera sync, una sola vez, sin pisar lo editado acá ni revivir lo
    borrado.

Correlo con:
    python verify/sync/verify_filas_rechazadas.py
"""

from pathlib import Path
import json
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from verify._dummy_db import crear_dummy_db
from verify.sync._fake_supabase import FakeSupabase, MarcasEnMemoria
from db.database import DatabaseManager
from db.schema_migrations import MARCA_ESCRITURA_SYNC
from services.gastos_compartidos_service import SharedExpensesService
from sync.sync_engine import REPARACION_RECHAZADAS, SyncEngine

BRUNO = "f5ca8a42-a039-4a46-998e-2b01dbb28e9c"
NOELIA = "3cb96dd5-e56b-47b6-803f-63410d9c3bdd"
MARCA_EN_EL_FUTURO = "9999-12-31T00:00:00+00:00"

BANCO = "ffffffff-0000-4000-8000-000000000001"
TARJETA = "00000000-0000-4000-8000-000000000002"  # menor que BANCO: baja primero
COMPRA = "10000000-0000-4000-8000-000000000003"
CUOTA = "20000000-0000-4000-8000-000000000004"
TX_USD = "30000000-0000-4000-8000-000000000005"
TX_ARS = "30000000-0000-4000-8000-000000000006"
G_USD = "40000000-0000-4000-8000-000000000007"
G_CUOTA = "40000000-0000-4000-8000-000000000008"
G_AJENO = "40000000-0000-4000-8000-000000000009"
G_RARO = "40000000-0000-4000-8000-00000000000a"
HUERFANA = "50000000-0000-4000-8000-00000000000b"
INEXISTENTE = "60000000-0000-4000-8000-00000000000c"


def main() -> None:
    casos_ok = 0
    casos_total = 0

    def caso(descripcion: str, esperado, obtenido) -> None:
        nonlocal casos_ok, casos_total
        casos_total += 1
        ok = esperado == obtenido
        casos_ok += ok
        print(f"{'✅' if ok else '❌'} {descripcion} — esperado: {esperado!r}, obtenido: {obtenido!r}")

    fake = FakeSupabase()

    def base(nombre: str) -> DatabaseManager:
        path = crear_dummy_db()
        print(f"Dummy DB ({nombre}): {path}")
        manager = DatabaseManager(db_path=path)
        manager.inicializar()
        return manager

    def motor(m: DatabaseManager, usuario: str = BRUNO) -> tuple[SyncEngine, MarcasEnMemoria]:
        marcas = MarcasEnMemoria()
        return SyncEngine(m, None, cliente=fake, usuario_id=usuario, marcas=marcas), marcas

    def valor(m: DatabaseManager, sql: str, *params):
        fila = m.fetchone(sql, params)
        return fila[0] if fila is not None else None

    def moneda(m: DatabaseManager, gasto_id: str):
        return valor(m, "SELECT moneda_codigo FROM gastos_compartidos WHERE id = ?;", gasto_id)

    def existe(m: DatabaseManager, tabla: str, fila_id: str) -> bool:
        return valor(m, f"SELECT COUNT(*) FROM {tabla} WHERE id = ?;", fila_id) == 1

    def escribir(m: DatabaseManager, sql: str, *params) -> None:
        m.conn.execute(sql, params)
        m.conn.commit()

    def subir_como_v4(gasto_id: str) -> None:
        """Le saca la moneda a la fila remota: así la dejaba una versión anterior a v5."""
        datos = fake.datos(gasto_id)
        datos.pop("moneda_id", None)
        fake.reescribir_datos(gasto_id, datos)

    # ============================================================
    print("--- La instalación vieja: una tarjeta con su compra, y gastos compartidos ---")
    # ============================================================
    origen = base("ORIGEN")
    hogar_id = SharedExpensesService(origen).create_hogar("BRUNO", "CASA").entity_id
    categoria = valor(origen, "SELECT id FROM categorias WHERE subcategoria = 'SUPERMERCADO';")
    escribir(origen, "INSERT INTO cuentas (id, nombre, tipo) VALUES (?, 'BANCO X', 'debito');", BANCO)
    escribir(origen, "INSERT INTO cuentas (id, nombre, tipo, cuenta_pago_id) VALUES (?, 'TARJETA X', 'credito', ?);",
             TARJETA, BANCO)
    escribir(
        origen,
        "INSERT INTO compras_cuotas (id, fecha_compra, concepto, cuenta_id, categoria_id, moneda_codigo, "
        "monto_total_minor, total_cuotas, monto_por_cuota_minor) VALUES (?, '2026-11-02', 'VUELO', ?, ?, 'USD', 20000, 1, 20000);",
        COMPRA, TARJETA, categoria,
    )
    escribir(
        origen,
        "INSERT INTO cuotas_credito (id, compra_id, numero_cuota, mes_proyectado, anio_proyectado, monto_cuota_minor) "
        "VALUES (?, ?, 1, 11, 2026, 20000);", CUOTA, COMPRA,
    )
    for tx_id, codigo, concepto in ((TX_USD, "USD", "HOTEL"), (TX_ARS, "ARS", "SUPER")):
        escribir(
            origen,
            "INSERT INTO transacciones (id, fecha, concepto, cuenta_id, categoria_id, moneda_codigo, monto_minor, tipo_movimiento) "
            "VALUES (?, '2026-11-05', ?, ?, ?, ?, 10000, 'egreso');", tx_id, concepto, BANCO, categoria, codigo,
        )
    for gasto_id, tipo, origen_id, codigo in (
        (G_USD, "transaccion", TX_USD, "USD"), (G_CUOTA, "cuota_credito", CUOTA, "USD"),
        (G_AJENO, "transaccion", INEXISTENTE, "USD"),
    ):
        escribir(
            origen,
            "INSERT INTO gastos_compartidos (id, hogar_id, pagador, origen_tipo, origen_id, categoria_id, moneda_codigo, "
            "monto_base_minor, coeficiente_deuda, monto_adeudado_minor, fecha) "
            "VALUES (?, ?, 'BRUNO', ?, ?, ?, ?, 10000, 50, 5000, '2026-11-05');",
            gasto_id, hogar_id, tipo, origen_id, categoria, codigo,
        )
    caso("ORIGEN: sync OK", True, motor(origen)[0].sync_completo().success)
    for gasto_id in (G_USD, G_CUOTA, G_AJENO):
        subir_como_v4(gasto_id)
    # La tarjeta, subida antes que el banco con el que se paga.
    fake.fila(TARJETA)["updated_at"] = "2026-09-01T00:00:00+00:00"

    # ============================================================
    print("\n--- Una base nueva baja todo ---")
    # ============================================================
    nueva = base("NUEVA")
    motor_nueva, _ = motor(nueva)
    resultado = motor_nueva.sync_completo()
    caso("Sin errores", (True, 0), (resultado.success, resultado.errores))
    caso("Entró la tarjeta, que bajó antes que su cuenta de pago", True, existe(nueva, "cuentas", TARJETA))
    caso("Entraron su compra y su cuota", (True, True),
         (existe(nueva, "compras_cuotas", COMPRA), existe(nueva, "cuotas_credito", CUOTA)))
    caso("Gasto sin moneda, de una transacción en USD", "USD", moneda(nueva, G_USD))
    caso("Gasto sin moneda, de una cuota en USD", "USD", moneda(nueva, G_CUOTA))
    caso("Gasto sin moneda, con el origen en otra base: ARS", "ARS", moneda(nueva, G_AJENO))
    caso("La moneda supuesta no se subió a Supabase", False, "moneda_id" in fake.datos(G_AJENO))
    caso("Otra sync no vuelve a bajar nada", 0, motor_nueva.sync_completo().bajadas)

    # ============================================================
    print("\n--- La moneda real reemplaza a la supuesta, nunca al revés ---")
    # ============================================================
    datos = fake.datos(G_AJENO)
    fake.table("deltabalance_compartidos").upsert(
        [{**fake.fila(G_AJENO), "datos": json.dumps({**datos, "moneda_id": 2})}], on_conflict="uuid").execute()
    motor_nueva.sync_completo()
    caso("El autor sube USD: se corrige acá", "USD", moneda(nueva, G_AJENO))
    fake.table("deltabalance_compartidos").upsert(
        [{**fake.fila(G_AJENO), "datos": json.dumps({**datos, "monto_adeudado_minor": 7000})}], on_conflict="uuid").execute()
    motor_nueva.sync_completo()
    caso("Una versión vieja edita el monto sin mandar moneda: entra el monto y sigue en USD", ("USD", 7000),
         (moneda(nueva, G_AJENO), valor(nueva, "SELECT monto_adeudado_minor FROM gastos_compartidos WHERE id = ?;", G_AJENO)))

    # ============================================================
    print("\n--- Lo que de verdad no se puede guardar sigue siendo un error ---")
    # ============================================================
    fake.table("deltabalance_compartidos").upsert(
        [{**fake.fila(G_USD), "uuid": G_RARO, "datos": json.dumps({**fake.datos(G_USD), "id": G_RARO, "moneda_id": 99})}],
        on_conflict="uuid").execute()
    fake.table("deltabalance_filas").upsert(
        [{**fake.fila(TARJETA), "uuid": HUERFANA, "datos": json.dumps(
            {**fake.datos(TARJETA), "id": HUERFANA, "nombre": "HUERFANA", "cuenta_pago_id": INEXISTENTE})}],
        on_conflict="uuid").execute()
    resultado = motor_nueva.sync_completo()
    caso("Moneda desconocida y tarjeta sin su cuenta: un error cada una", 2, resultado.errores)
    caso("Ninguna de las dos entró", (False, False),
         (existe(nueva, "gastos_compartidos", G_RARO), existe(nueva, "cuentas", HUERFANA)))
    del fake.tablas["deltabalance_compartidos"][G_RARO]
    del fake.tablas["deltabalance_filas"][HUERFANA]

    # ============================================================
    print("\n--- Recuperación: una base que ya había dejado las filas atrás de su marca ---")
    # ============================================================
    atrasada = base("ATRASADA")
    motor_a, marcas_a = motor(atrasada)
    motor_a.sync_completo()
    # Como la dejó la versión anterior: sin esas filas (borradas sin pasar por los
    # triggers, no es un borrado del usuario) y sin la clave de la reparación.
    conn = atrasada.conn
    conn.execute("INSERT INTO sync_estado (clave, valor) VALUES (?, '1');", (MARCA_ESCRITURA_SYNC,))
    for tabla, fila_id in (("gastos_compartidos", G_USD), ("gastos_compartidos", G_CUOTA),
                           ("cuotas_credito", CUOTA), ("compras_cuotas", COMPRA), ("cuentas", TARJETA)):
        conn.execute(f"DELETE FROM {tabla} WHERE id = ?;", (fila_id,))
    conn.execute("DELETE FROM sync_estado WHERE clave IN (?, ?);", (MARCA_ESCRITURA_SYNC, REPARACION_RECHAZADAS))
    conn.commit()
    caso("Preparación: nada quedó como borrado a subir", 0, valor(atrasada, "SELECT COUNT(*) FROM sync_cambios;"))
    for clave in marcas_a.marcas:
        marcas_a.marcas[clave] = MARCA_EN_EL_FUTURO
    # Cambios propios sin subir: una edición y un borrado.
    escribir(atrasada, "UPDATE transacciones SET concepto = 'EDITADO ACA' WHERE id = ?;", TX_USD)
    escribir(atrasada, "DELETE FROM transacciones WHERE id = ?;", TX_ARS)
    resultado = motor_a.sync_completo()
    caso("Sync sin errores", (True, 0), (resultado.success, resultado.errores))
    caso("Volvieron la tarjeta, la compra, la cuota y los dos gastos", [True] * 5,
         [existe(atrasada, t, i) for t, i in (("cuentas", TARJETA), ("compras_cuotas", COMPRA), ("cuotas_credito", CUOTA),
                                              ("gastos_compartidos", G_USD), ("gastos_compartidos", G_CUOTA))])
    caso("La edición local sin subir no se pisó", "EDITADO ACA",
         valor(atrasada, "SELECT concepto FROM transacciones WHERE id = ?;", TX_USD))
    caso("Lo borrado acá no revivió", False, existe(atrasada, "transacciones", TX_ARS))
    caso("La reparación quedó anotada", True,
         valor(atrasada, "SELECT valor FROM sync_estado WHERE clave = ?;", REPARACION_RECHAZADAS) is not None)
    caso("No quedó nada pendiente de subir", 0, motor_a.contar_pendientes())

    print(f"\n{casos_ok}/{casos_total} casos OK")


if __name__ == "__main__":
    main()
