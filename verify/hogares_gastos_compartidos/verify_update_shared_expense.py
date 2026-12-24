"""
verify/hogares_gastos_compartidos/verify_update_shared_expense.py

Verifica SharedExpensesService.update_shared_expense() extendido para la
edición inline de ui/screens/deudas_y_compartidos.py: además de
descripcion, ahora acepta monto_base_minor, coeficiente_deuda y fecha
(sentinel NO_CAMBIAR = no tocar).

Qué se prueba y por qué (schema v5, docs/DATA_MODEL_DECISIONS.md sección 41:
gastos_compartidos es un libro de movimientos como `deudas`, ninguna fila
depende de otra, así que cualquiera se edita siempre):

- Al cambiar monto base o coeficiente se recalcula monto_adeudado_minor =
  round(monto_base_minor * coeficiente_deuda / 100).
- Un gasto con un pago cargado también se edita, y el pago no cambia: el
  saldo del hogar es la suma de las filas tal como quedaron.
- Una FILA MANUAL (un pago) también: monto, descripción, fecha.
- La moneda se puede corregir; una que no existe se rechaza.
- Si un campo se rechaza no se escribe ninguno de la misma llamada.
- Validaciones de forma (fecha, monto 0, coeficiente fuera de rango) y de
  pertenencia (gasto inexistente / de otro hogar).

Correlo con:
    python verify/hogares_gastos_compartidos/verify_update_shared_expense.py
"""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from verify._dummy_db import crear_dummy_db
from db.database import DatabaseManager
from services.gastos_compartidos_service import (
    GastoCompartidoNotFoundError,
    SharedExpensesError,
    SharedExpensesService,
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
        except tipo_esperado as e:
            casos_ok += 1
            print(f"✅ {descripcion} — lanzó {tipo_esperado.__name__} como se esperaba ({e})")
        except Exception as e:
            print(f"❌ {descripcion} — esperaba {tipo_esperado.__name__}, se lanzó {type(e).__name__}: {e!r}")

    db_path = crear_dummy_db()
    print(f"Dummy DB creada en: {db_path}\n")

    manager = DatabaseManager(db_path=db_path)
    manager.inicializar()
    svc = SharedExpensesService(manager)

    cat_id = manager.fetchone("SELECT id FROM categorias WHERE tipo = 'egreso' LIMIT 1;")["id"]
    hogar = svc.create_hogar(nombre_creador_local="bruno", nombre_hogar="Hogar Update GC").entity_id
    hogar_2 = svc.create_hogar(nombre_creador_local="otra", nombre_hogar="Otro hogar").entity_id

    def nuevo_gasto(origen_id: str, monto_base_minor: int, fecha: str) -> str:
        # origen_id/monto/fecha distintos en cada gasto: add_shared_expense()
        # bloquea origen repetido, y el repositorio bloquea gastos idénticos
        # creados con menos de 5 segundos de diferencia.
        return svc.add_shared_expense(
            hogar_id=hogar, pagador="bruno", origen_tipo="transaccion", origen_id=origen_id,
            categoria_id=cat_id, monto_base_minor=monto_base_minor, coeficiente_deuda=50.0,
            moneda_codigo="ARS", fecha=fecha, descripcion="Supermercado",
        ).entity_id

    def gasto(gasto_id: str):
        return svc._gastos_repo.obtener_por_id(gasto_id)

    def saldo() -> int:
        return svc.get_net_balance(hogar)["saldo_neto_minor"]

    # ============================================================
    print("--- Editar monto base recalcula el adeudado ---")
    # ============================================================
    g1 = nuevo_gasto("9001", 10000, "2026-02-01")
    caso("arranque: monto_adeudado_minor = round(10000 * 50 / 100) = 5000", 5000, gasto(g1)["monto_adeudado_minor"])

    res = svc.update_shared_expense(gasto_id=g1, hogar_id=hogar, monto_base_minor=30000)
    fila = gasto(g1)
    caso("update_shared_expense(monto_base_minor=...) devuelve success=True", True, res.success)
    caso("monto_base_minor = 30000", 30000, fila["monto_base_minor"])
    caso("monto_adeudado_minor recalculado = round(30000 * 50 / 100) = 15000", 15000, fila["monto_adeudado_minor"])
    caso("el saldo del hogar acompaña = 15000", 15000, saldo())
    caso("el coeficiente no se tocó", 50.0, fila["coeficiente_deuda"])

    # ============================================================
    print("\n--- Editar coeficiente recalcula con el monto base actual ---")
    # ============================================================
    res = svc.update_shared_expense(gasto_id=g1, hogar_id=hogar, coeficiente_deuda=33.3)
    fila = gasto(g1)
    caso("update_shared_expense(coeficiente_deuda=...) devuelve success=True", True, res.success)
    caso("coeficiente_deuda = 33.3", 33.3, fila["coeficiente_deuda"])
    caso("monto_adeudado_minor = round(30000 * 33.3 / 100) = 9990", 9990, fila["monto_adeudado_minor"])

    res = svc.update_shared_expense(gasto_id=g1, hogar_id=hogar, monto_base_minor=20000, coeficiente_deuda=100.0)
    fila = gasto(g1)
    caso("monto + coeficiente juntos: adeudado = round(20000 * 100 / 100) = 20000", 20000, fila["monto_adeudado_minor"])
    caso("…y el saldo del hogar = 20000", 20000, saldo())

    caso(
        "update_shared_expense() sin campos devuelve success=False",
        False,
        svc.update_shared_expense(gasto_id=g1, hogar_id=hogar).success,
    )

    # ============================================================
    print("\n--- Un gasto con un pago cargado también se edita (g1 aporta 20000 al saldo) ---")
    # ============================================================
    g2 = nuevo_gasto("9002", 8000, "2026-02-02")
    pago = svc.add_manual_entry(
        hogar_id=hogar, pagador="bruno", monto_minor=-4000, moneda_codigo="ARS", fecha="2026-02-05", descripcion="PAGO",
    ).entity_id
    caso("arranque: gasto 4000 + pago -4000 → el saldo es solo g1 (20000)", 20000, saldo())

    res = svc.update_shared_expense(gasto_id=g2, hogar_id=hogar, monto_base_minor=9000)
    caso("editar monto_base_minor con un pago cargado: success=True", True, res.success)
    caso("adeudado recalculado = round(9000 * 50 / 100) = 4500", 4500, gasto(g2)["monto_adeudado_minor"])
    caso("el pago no cambió (-4000)", -4000, gasto(pago)["monto_adeudado_minor"])
    caso("el saldo es la suma: 20000 + 4500 - 4000 = 20500", 20500, saldo())
    caso(
        "pasar el MISMO monto base actual no es un cambio (success=False, sin excepción)",
        False,
        svc.update_shared_expense(gasto_id=g2, hogar_id=hogar, monto_base_minor=9000).success,
    )

    svc.update_shared_expense(gasto_id=g2, hogar_id=hogar, descripcion="Supermercado Coto", fecha="2026-02-15")
    caso("descripción y fecha quedaron guardadas", ("Supermercado Coto", "2026-02-15"),
         (gasto(g2)["descripcion"], gasto(g2)["fecha"]))
    svc.update_shared_expense(gasto_id=g2, hogar_id=hogar, descripcion=None)
    caso("descripcion=None limpia la descripción", None, gasto(g2)["descripcion"])

    # ============================================================
    print("\n--- Una fila manual (el pago) también se edita ---")
    # ============================================================
    res = svc.update_shared_expense(
        gasto_id=pago, hogar_id=hogar, monto_base_minor=-1000, descripcion="TRANSFERENCIA", fecha="2026-02-06",
    )
    caso("editar monto + descripción + fecha del pago: success=True", True, res.success)
    caso("el pago guardó todo (coeficiente 100: adeudado = -1000)", (-1000, "TRANSFERENCIA", "2026-02-06"),
         (gasto(pago)["monto_adeudado_minor"], gasto(pago)["descripcion"], gasto(pago)["fecha"]))
    caso("sigue siendo una fila manual sin origen", ("manual", None), (gasto(pago)["origen_tipo"], gasto(pago)["origen_id"]))
    caso("el saldo acompaña: 20000 + 4500 - 1000 = 23500", 23500, saldo())

    # ============================================================
    print("\n--- Moneda ---")
    # ============================================================
    svc.update_shared_expense(gasto_id=g2, hogar_id=hogar, moneda_codigo="USD")
    caso("moneda_codigo corregida a USD, sin tocar el monto", ("USD", 4500),
         (gasto(g2)["moneda_codigo"], gasto(g2)["monto_adeudado_minor"]))
    caso_excepcion("moneda desconocida → SharedExpensesError", SharedExpensesError,
                   lambda: svc.update_shared_expense(gasto_id=g2, hogar_id=hogar, moneda_codigo="XYZ"))

    # ============================================================
    print("\n--- Validaciones ---")
    # ============================================================
    caso_excepcion("fecha con formato inválido → ValueError", ValueError,
                   lambda: svc.update_shared_expense(gasto_id=g1, hogar_id=hogar, fecha="15/02/2026"))
    caso_excepcion("monto_base_minor = 0 → ValueError", ValueError,
                   lambda: svc.update_shared_expense(gasto_id=g1, hogar_id=hogar, monto_base_minor=0))
    caso_excepcion("coeficiente_deuda = 0 → ValueError", ValueError,
                   lambda: svc.update_shared_expense(gasto_id=g1, hogar_id=hogar, coeficiente_deuda=0.0))
    caso_excepcion("coeficiente_deuda > 100 → ValueError", ValueError,
                   lambda: svc.update_shared_expense(gasto_id=g1, hogar_id=hogar, coeficiente_deuda=150.0))
    caso_excepcion("descripción válida + monto 0 en la misma llamada → ValueError", ValueError,
                   lambda: svc.update_shared_expense(gasto_id=g1, hogar_id=hogar, descripcion="NO DEBERÍA", monto_base_minor=0))
    caso("…y la descripción no se escribió a medias", "Supermercado", gasto(g1)["descripcion"])
    caso("tras los rechazos, g1 sigue con adeudado 20000", 20000, gasto(g1)["monto_adeudado_minor"])
    caso_excepcion("gasto_id inexistente → GastoCompartidoNotFoundError", GastoCompartidoNotFoundError,
                   lambda: svc.update_shared_expense(gasto_id=999999, hogar_id=hogar, descripcion="X"))
    caso_excepcion("gasto de OTRO hogar → GastoCompartidoNotFoundError", GastoCompartidoNotFoundError,
                   lambda: svc.update_shared_expense(gasto_id=g1, hogar_id=hogar_2, descripcion="X"))

    manager.desconectar()

    print(f"\n--- Resumen: {casos_ok}/{casos_total} casos OK ---")


if __name__ == "__main__":
    main()
