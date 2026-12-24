"""
verify/hogares_gastos_compartidos/verify_aplicar_pago.py

Verifica cómo se registra un PAGO de gastos compartidos desde el schema v5
(docs/DATA_MODEL_DECISIONS.md sección 41): SharedExpensesService.
add_manual_entry().

(El nombre del archivo se conserva por historia — antes verificaba
aplicar_pago()/settle_expense() y después registrar_pago(); hoy un pago es
simplemente una fila manual, así que lo que se verifica es
add_manual_entry().)

Modelo v5: gastos_compartidos funciona EXACTAMENTE como `deudas` — un libro
de movimientos. Un pago (o cualquier ajuste) es una fila más, cargada a mano
con el signo que le da el usuario: origen_tipo = 'manual' (ORIGEN_MANUAL),
origen_id y categoria_id NULL, moneda_codigo la que se pasa, coeficiente
100 y monto_base_minor = monto_adeudado_minor = el monto tal cual. Ninguna
fila apunta a otra: no hay pendiente por gasto, ni "saldado", ni ajuste
(clamp) del monto. El saldo del hogar es SUM(monto_adeudado_minor) de todas
las filas.

Cubre:
  - add_manual_entry(): la fila persistida tiene origen_tipo 'manual',
    origen_id/categoria_id NULL, la moneda pasada, base = adeudado = monto
    (con su signo, sin tocar), coeficiente 100, la descripción.
  - Un monto POSITIVO también se guarda tal cual (el usuario decide el
    signo; ningún clamp).
  - get_net_balance() = SUM: gasto de 1000 + fila manual de -400 con el
    mismo pagador -> 600.
  - Signo por miembro: +600 para el pagador, -600 para el otro miembro.
  - Un pago en USD queda en USD (no se convierte ni se mezcla con ARS en la
    suma por moneda).
  - list_shared_expenses() incluye la fila manual (sin categoría).
  - list_shared_expenses() no tiene límite de cantidad (60 filas de un mes
    viejo + 1 nueva se ven todas) y date_from/date_to acotan el período,
    con los dos extremos incluidos.
  - Validaciones: monto 0 / fecha inválida -> ValueError; moneda
    desconocida -> SharedExpensesError; pagador que no es miembro ->
    MiembroNotFoundError; hogar inexistente -> HogarNotFoundError. Ninguna
    llamada rechazada inserta filas.

Correlo con:
    python verify/hogares_gastos_compartidos/verify_aplicar_pago.py
"""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from verify._dummy_db import crear_dummy_db
from db.database import DatabaseManager
from repositories.gastos_compartidos_repository import ORIGEN_MANUAL
from services.gastos_compartidos_service import (
    SharedExpensesService,
    SharedExpensesError,
    HogarNotFoundError,
    MiembroNotFoundError,
)


def main() -> None:
    casos_ok = 0
    casos_total = 0

    def caso(descripcion: str, esperado, obtenido) -> None:
        nonlocal casos_ok, casos_total
        casos_total += 1
        if esperado == obtenido:
            casos_ok += 1
            print(f"✅ {descripcion} — esperado: {esperado!r}, obtenido: {obtenido!r}")
        else:
            print(f"❌ {descripcion} — esperado: {esperado!r}, obtenido: {obtenido!r}")

    def caso_excepcion(descripcion: str, tipo_esperado, callable_) -> None:
        nonlocal casos_ok, casos_total
        casos_total += 1
        try:
            callable_()
            print(f"❌ {descripcion} — esperaba {tipo_esperado.__name__}, no se lanzó ninguna excepción")
        except tipo_esperado:
            casos_ok += 1
            print(f"✅ {descripcion} — lanzó {tipo_esperado.__name__} como se esperaba")
        except Exception as e:
            print(f"❌ {descripcion} — esperaba {tipo_esperado.__name__}, se lanzó {type(e).__name__}: {e!r}")

    db_path = crear_dummy_db()
    print(f"Dummy DB creada en: {db_path}\n")

    manager = DatabaseManager(db_path=db_path)
    manager.inicializar()
    svc = SharedExpensesService(manager)
    repo = svc._gastos_repo

    cat_id = manager.fetchone("SELECT id FROM categorias WHERE tipo = 'egreso' LIMIT 1;")["id"]

    resultado_hogar = svc.create_hogar(nombre_creador_local="bruno", nombre_hogar="Hogar Pagos")
    hogar = resultado_hogar.entity_id
    svc.join_hogar(codigo_invitacion=resultado_hogar.data["codigo_invitacion"], nombre_local="martina")

    def contar_filas(hogar_id: str) -> int:
        return manager.fetchone(
            "SELECT COUNT(*) AS n FROM gastos_compartidos WHERE hogar_id = ?;", (hogar_id,),
        )["n"]

    # ============================================================
    # Gasto + pago manual -> saldo = SUM
    # ============================================================
    print("--- Gasto de 1000 + pago manual de -400 (mismo pagador) ---")
    # El origen es ficticio (tx-5001 no existe en la DB): por eso se pasa
    # moneda_codigo explícito — add_shared_expense() solo la deriva del
    # origen cuando no se la dan.
    gasto = svc.add_shared_expense(
        hogar_id=hogar, pagador="bruno", origen_tipo="transaccion", origen_id="tx-5001",
        categoria_id=cat_id, monto_base_minor=1000, coeficiente_deuda=100.0, fecha="2026-04-01",
        moneda_codigo="ARS",
    )
    caso("gasto: monto_adeudado_minor = 1000", 1000, gasto.data["monto_adeudado_minor"])
    caso("hogar sin pagos: saldo neto = 1000", 1000, svc.get_net_balance(hogar)["saldo_neto_minor"])

    pago = svc.add_manual_entry(
        hogar_id=hogar, pagador="bruno", monto_minor=-400, moneda_codigo="ARS",
        fecha="2026-04-05", descripcion="TRANSFERENCIA PARCIAL",
    )
    caso("add_manual_entry(): success=True", True, pago.success)
    caso("add_manual_entry(): data.monto_adeudado_minor = -400 (signo tal cual)", -400, pago.data["monto_adeudado_minor"])
    caso("add_manual_entry(): data.moneda_codigo = 'ARS'", "ARS", pago.data["moneda_codigo"])

    fila = repo.obtener_por_id(pago.entity_id)
    caso("la fila manual existe en gastos_compartidos", True, fila is not None)
    caso("fila manual: origen_tipo = 'manual'", ORIGEN_MANUAL, fila["origen_tipo"])
    caso("fila manual: origen_id = NULL (no apunta a ningún gasto)", None, fila["origen_id"])
    caso("fila manual: categoria_id = NULL", None, fila["categoria_id"])
    caso("fila manual: moneda_codigo = 'ARS'", "ARS", fila["moneda_codigo"])
    caso("fila manual: pagador = 'bruno'", "bruno", fila["pagador"])
    caso("fila manual: hogar correcto", hogar, fila["hogar_id"])
    caso("fila manual: monto_base_minor = -400", -400, fila["monto_base_minor"])
    caso("fila manual: monto_adeudado_minor = -400", -400, fila["monto_adeudado_minor"])
    caso("fila manual: coeficiente_deuda = 100", 100, fila["coeficiente_deuda"])
    caso("fila manual: fecha = '2026-04-05'", "2026-04-05", fila["fecha"])
    caso("fila manual: conserva la descripción", "TRANSFERENCIA PARCIAL", fila["descripcion"])
    caso("el gasto original NO se modificó (sigue en 1000)", 1000,
         repo.obtener_por_id(gasto.entity_id)["monto_adeudado_minor"])

    saldo = svc.get_net_balance(hogar)["saldo_neto_minor"]
    suma = manager.fetchone(
        "SELECT SUM(monto_adeudado_minor) AS s FROM gastos_compartidos WHERE hogar_id = ?;", (hogar,),
    )["s"]
    caso("get_net_balance() tras el pago = 1000 - 400 = 600", 600, saldo)
    caso("get_net_balance() = SUM(monto_adeudado_minor) de todas las filas del hogar", suma, saldo)

    # ============================================================
    # Signo por miembro
    # ============================================================
    print("\n--- Signo por miembro ---")

    def neto_de(hogar_id: str, miembro: str, moneda: str = "ARS") -> int:
        # Desde la perspectiva de `miembro`: lo adeudado en las filas que él
        # pagó le suma; lo de las filas que pagó el otro, le resta.
        filas = manager.fetchall(
            "SELECT pagador, monto_adeudado_minor FROM gastos_compartidos "
            "WHERE hogar_id = ? AND moneda_codigo = ?;",
            (hogar_id, moneda),
        )
        return sum(f["monto_adeudado_minor"] if f["pagador"] == miembro else -f["monto_adeudado_minor"] for f in filas)

    caso("neto desde la perspectiva de bruno (pagador): 1000 - 400 = 600", 600, neto_de(hogar, "bruno"))
    caso("neto desde la perspectiva de martina: -600", -600, neto_de(hogar, "martina"))

    # ============================================================
    # El signo lo decide el usuario — positivo también vale, sin clamp
    # ============================================================
    print("\n--- Monto positivo: se guarda tal cual, sin ajuste ---")
    hogar_pos = svc.create_hogar(nombre_creador_local="bruno", nombre_hogar="Hogar Positivo").entity_id
    ajuste = svc.add_manual_entry(
        hogar_id=hogar_pos, pagador="bruno", monto_minor=250000, moneda_codigo="ARS", fecha="2026-04-06",
    )
    fila_ajuste = repo.obtener_por_id(ajuste.entity_id)
    caso("fila manual positiva: monto_adeudado_minor = +250000 (sin clamp ni inversión)", 250000, fila_ajuste["monto_adeudado_minor"])
    caso("fila manual positiva: descripción None si no se pasa", None, fila_ajuste["descripcion"])
    caso("hogar con una sola fila manual: saldo neto = 250000 (no hace falta un gasto previo)",
         250000, svc.get_net_balance(hogar_pos)["saldo_neto_minor"])

    # ============================================================
    # Pago en USD queda en USD
    # ============================================================
    print("\n--- Pago en USD ---")
    hogar_usd = svc.create_hogar(nombre_creador_local="bruno", nombre_hogar="Hogar USD").entity_id
    svc.add_shared_expense(
        hogar_id=hogar_usd, pagador="bruno", origen_tipo="transaccion", origen_id="tx-5002",
        categoria_id=cat_id, monto_base_minor=10000, coeficiente_deuda=50.0, fecha="2026-04-02",
        moneda_codigo="ARS",
    )
    pago_usd = svc.add_manual_entry(
        hogar_id=hogar_usd, pagador="bruno", monto_minor=-2000, moneda_codigo="USD", fecha="2026-04-07",
    )
    caso("pago en USD: la fila guarda moneda_codigo = 'USD'", "USD", repo.obtener_por_id(pago_usd.entity_id)["moneda_codigo"])
    caso("suma por moneda: ARS = 5000 (el pago en USD no la toca)", 5000, neto_de(hogar_usd, "bruno", "ARS"))
    caso("suma por moneda: USD = -2000", -2000, neto_de(hogar_usd, "bruno", "USD"))

    # ============================================================
    # list_shared_expenses() incluye la fila manual
    # ============================================================
    print("\n--- list_shared_expenses() ---")
    por_id = {f["id"]: dict(f) for f in svc.list_shared_expenses(hogar)}
    caso("list_shared_expenses(): devuelve el gasto y la fila manual (2 filas)", 2, len(por_id))
    caso("list_shared_expenses(): la fila manual trae origen_tipo 'manual'", ORIGEN_MANUAL, por_id[pago.entity_id]["origen_tipo"])
    caso("list_shared_expenses(): la fila manual trae category_name = None (LEFT JOIN sin categoría)",
         None, por_id[pago.entity_id]["category_name"])
    caso("list_shared_expenses(): ya no existe la columna pendiente_minor",
         False, "pendiente_minor" in por_id[pago.entity_id])

    print("\n--- list_shared_expenses(): sin límite y por período ---")
    hogar_largo = svc.create_hogar(nombre_creador_local="bruno", nombre_hogar="Hogar Largo").entity_id
    for i in range(60):  # montos distintos: el repositorio rechaza dos filas idénticas seguidas
        svc.add_manual_entry(
            hogar_id=hogar_largo, pagador="bruno", monto_minor=100 + i, moneda_codigo="ARS",
            fecha="2025-01-01" if i < 30 else "2025-01-31",
        )
    svc.add_manual_entry(hogar_id=hogar_largo, pagador="bruno", monto_minor=-50, moneda_codigo="USD", fecha="2025-02-01")
    caso("sin fechas: trae las 61 filas (antes, solo las 50 más recientes)", 61, len(svc.list_shared_expenses(hogar_largo)))
    caso("enero completo: 60 filas (incluye el 01 y el 31)", 60,
         len(svc.list_shared_expenses(hogar_largo, date_from="2025-01-01", date_to="2025-01-31")))
    caso("solo date_to = 2025-01-31: 60 filas (deja afuera febrero)", 60,
         len(svc.list_shared_expenses(hogar_largo, date_to="2025-01-31")))
    febrero = svc.list_shared_expenses(hogar_largo, date_from="2025-02-01")
    caso("solo date_from = 2025-02-01: 1 fila", 1, len(febrero))
    caso("cada fila trae su moneda (currency_code, currency_symbol, decimales)", ("USD", "U$S", 2),
         (febrero[0]["currency_code"], febrero[0]["currency_symbol"], febrero[0]["decimales"]))

    # ============================================================
    # Validaciones
    # ============================================================
    print("\n--- add_manual_entry() — validaciones ---")
    filas_antes = contar_filas(hogar)
    caso_excepcion(
        "monto_minor = 0 lanza ValueError",
        ValueError,
        lambda: svc.add_manual_entry(hogar_id=hogar, pagador="bruno", monto_minor=0, moneda_codigo="ARS", fecha="2026-04-12"),
    )
    caso_excepcion(
        "fecha inválida ('12/04/2026') lanza ValueError",
        ValueError,
        lambda: svc.add_manual_entry(hogar_id=hogar, pagador="bruno", monto_minor=-100, moneda_codigo="ARS", fecha="12/04/2026"),
    )
    caso_excepcion(
        "moneda desconocida ('XYZ') lanza SharedExpensesError",
        SharedExpensesError,
        lambda: svc.add_manual_entry(hogar_id=hogar, pagador="bruno", monto_minor=-100, moneda_codigo="XYZ", fecha="2026-04-12"),
    )
    caso_excepcion(
        "pagador que no es miembro ('pedro') lanza MiembroNotFoundError",
        MiembroNotFoundError,
        lambda: svc.add_manual_entry(hogar_id=hogar, pagador="pedro", monto_minor=-100, moneda_codigo="ARS", fecha="2026-04-12"),
    )
    caso_excepcion(
        "hogar inexistente lanza HogarNotFoundError",
        HogarNotFoundError,
        lambda: svc.add_manual_entry(hogar_id="no-existe", pagador="bruno", monto_minor=-100, moneda_codigo="ARS", fecha="2026-04-12"),
    )
    caso("tras los rechazos, el hogar sigue con la misma cantidad de filas", filas_antes, contar_filas(hogar))
    caso("tras los rechazos, el saldo neto sigue en 600", 600, svc.get_net_balance(hogar)["saldo_neto_minor"])

    manager.desconectar()

    print(f"\n--- Resumen: {casos_ok}/{casos_total} casos OK ---")


if __name__ == "__main__":
    main()
