"""
DeltaBalance — ui/components/compartir_gasto.py

Ícono + flujo de "Compartir" para una fila YA GUARDADA del Registro de
transacciones (nunca en la fila de carga vacía). build_icon() decide su
propio estado consultando SharedExpensesService.get_shared_expense_by_origin()
para esa transacción puntual:

- Sin gasto compartido asociado: ícono outline (ft.Icons.PEOPLE_OUTLINE),
  tocarlo abre el flujo para cargar uno.
- Con gasto compartido asociado: ícono relleno (ft.Icons.PEOPLE), tocarlo
  muestra el detalle de solo lectura en vez de ofrecer crear uno nuevo
  (evita duplicados — mismo criterio que GastoCompartidoDuplicadoError, que
  el propio service ya usa internamente).

Identidad del usuario local: la app todavía no tiene autenticación real
(hogar_miembros.usuario_local es un string simple — auth con Supabase llega
en una fase futura, ver docstring de services/gastos_compartidos_service.py).
Mientras tanto, el nombre que te identifica en los hogares compartidos se
guarda en page.client_storage, la primera vez que creás o te unís a un
hogar desde acá — no hay pantalla de configuración separada para esto
todavía. El get/set en sí vive en ui/components/usuario_local.py (extraído
de acá cuando ui/components/compartir_compra.py necesitó la misma lógica,
para no duplicarla) — ver ese módulo para el detalle de por qué no está
confirmado contra una instalación real de Flet 0.86.5.

Íconos: PEOPLE / PEOPLE_OUTLINE es el par outline/filled estándar de
Material Icons — no confirmados contra la versión instalada (mismo caveat
que flet_charts.PieChart en docs/FLET_API_NOTES.md, regla 2) — avisar si no
existen corriendo la app.

Reparto: [%] [0.XX] [$] con vista previa del adeudado — ver
ui/components/reparto_compartido.py (compartido con compartir_compra.py y
compartir_varios.py). Un ingreso elige el reparto igual que un gasto (no se
presupone el 100%), con monto base negativo.

Reglas de arquitectura: solo SharedExpensesService — nunca repositories/ ni
db/ directo (CLAUDE.md §2/§3).
"""

from typing import Callable

import flet as ft

from services.gastos_compartidos_service import SharedExpensesError, SharedExpensesService
from ui.components.reparto_compartido import RepartoCompartido
from ui.components.tipo_valor import TIPO_COEFICIENTE
from ui.components.usuario_local import abrir_dialogo_sin_hogar, obtener_usuario_local, ordenar_hogares
from utils.money import amount_display

# --- Configuración de layout ---
ANCHO_DIALOGO = 360
ESPACIADO = 10


def build_icon(
    page: ft.Page,
    shared_expenses_service: SharedExpensesService,
    transaccion: dict,
    on_cambio: Callable[[], None],
) -> tuple[ft.Control, bool]:
    """
    Returns:
        (control, ya_compartido) — el caller (registro_transacciones.py)
        usa ya_compartido para decidir si el ícono queda siempre visible
        (indicador persistente de "ya compartido") o solo aparece al hover
        de la fila (acción de descubrimiento cuando todavía no se compartió).
    """
    gasto_existente = shared_expenses_service.get_shared_expense_by_origin("transaccion", transaccion["id"])
    ya_compartido = gasto_existente is not None

    def _mostrar_mensaje(mensaje: str, es_error: bool = False) -> None:
        snack = ft.SnackBar(content=ft.Text(mensaje), bgcolor=ft.Colors.ERROR_CONTAINER if es_error else None)
        page.overlay.append(snack)
        snack.open = True
        page.update()

    def _cerrar_dialogo(e=None) -> None:
        page.pop_dialog()

    # ------------------------------------------------------------
    # PASO "sin hogar todavía": diálogo compartido con compartir_compra.py
    # (ver ui/components/usuario_local.py) — crear uno nuevo o unirse por
    # código.
    # ------------------------------------------------------------
    def _abrir_sin_hogar(nombre_prellenado: str) -> None:
        abrir_dialogo_sin_hogar(page, shared_expenses_service, nombre_prellenado, on_listo=_abrir_flujo)

    # ------------------------------------------------------------
    # PASO "cargar el gasto compartido" — popover compacto
    # ------------------------------------------------------------
    def _abrir_cargar_gasto(usuario_local: str, mis_hogares: list[dict]) -> None:
        hogar_seleccionado = {"id": mis_hogares[0]["hogar_id"]}
        # Ingreso: monto base negativo, así el adeudado sale negativo. Pide el
        # reparto igual que un gasto (pedido explícito: no se presupone que
        # un ingreso se comparte al 100%).
        es_ingreso = transaccion["tipo_movimiento"] == "ingreso"
        monto_base = -transaccion["monto_minor"] if es_ingreso else transaccion["monto_minor"]
        # [%] [0.XX] [$] (ui/components/reparto_compartido.py); arranca en
        # 0.XX, el formato que tenía este diálogo.
        reparto = RepartoCompartido(
            page, shared_expenses_service, usuario_local, hogar_seleccionado["id"],
            decimales=transaccion["decimales"], tipo_inicial=TIPO_COEFICIENTE,
            base_minor=monto_base, simbolo=transaccion["currency_symbol"] or "",
            autofocus=(len(mis_hogares) == 1),
            # Enter no comparte: del valor pasa al botón (ahí Enter o click confirman).
            on_enter=lambda: page.run_task(boton_confirmar.focus),
        )

        def _on_select_hogar(e: ft.ControlEvent) -> None:
            hogar_seleccionado["id"] = dropdown_hogar.value
            reparto.cambiar_hogar(hogar_seleccionado["id"])

        controles: list[ft.Control] = []

        if len(mis_hogares) > 1:
            dropdown_hogar = ft.Dropdown(
                label="HOGAR",
                options=[
                    ft.dropdown.Option(key=str(h["hogar_id"]), text=(h["nombre"] or f"HOGAR #{h['hogar_id']}").upper())
                    for h in mis_hogares
                ],
                value=str(hogar_seleccionado["id"]),
                on_select=_on_select_hogar,
                autofocus=True,
            )
            controles.append(dropdown_hogar)
        controles.append(reparto.control)

        def _confirmar(e=None) -> None:
            try:
                coeficiente = reparto.porcentaje(monto_base)
            except ValueError as err:
                _mostrar_mensaje(str(err), es_error=True)
                return

            try:
                resultado = shared_expenses_service.add_shared_expense(
                    hogar_id=hogar_seleccionado["id"],
                    pagador=usuario_local,
                    origen_tipo="transaccion",
                    origen_id=transaccion["id"],
                    categoria_id=transaccion["categoria_id"],
                    monto_base_minor=monto_base,
                    coeficiente_deuda=coeficiente,
                    fecha=transaccion["fecha"],
                )
            except (SharedExpensesError, ValueError) as err:
                _mostrar_mensaje(str(err), es_error=True)
                return
            _cerrar_dialogo()
            _mostrar_mensaje(f"GASTO COMPARTIDO #{resultado.entity_id} REGISTRADO.")
            on_cambio()

        boton_confirmar = ft.ElevatedButton(content=ft.Text("CONFIRMAR"), on_click=_confirmar)
        dialogo = ft.AlertDialog(
            modal=True,
            title=ft.Text("COMPARTIR ESTE MOVIMIENTO"),
            content=ft.Container(
                width=ANCHO_DIALOGO,
                content=ft.Column(controles, tight=True, spacing=ESPACIADO, scroll=ft.ScrollMode.AUTO),
            ),
            actions=[
                ft.TextButton(content=ft.Text("CANCELAR"), on_click=_cerrar_dialogo),
                boton_confirmar,
            ],
            actions_alignment=ft.MainAxisAlignment.END,
        )
        page.show_dialog(dialogo)

    # ------------------------------------------------------------
    # PASO "ya compartido" — detalle de solo lectura
    # ------------------------------------------------------------
    def _abrir_detalle(gasto) -> None:
        monto_texto = amount_display(
            gasto["monto_adeudado_minor"], transaccion["decimales"], transaccion["currency_symbol"] or "",
        )
        dialogo = ft.AlertDialog(
            modal=True,
            title=ft.Text("Gasto compartido"),
            content=ft.Container(
                width=ANCHO_DIALOGO,
                content=ft.Column(
                    [
                        ft.Text(f"Pagador: {gasto['pagador']}"),
                        ft.Text(f"Coeficiente: {gasto['coeficiente_deuda']}%"),
                        ft.Text(f"Monto adeudado: {monto_texto}"),
                        # Schema v5: gastos_compartidos ya no tiene `estado` (el pendiente se
                        # calcula con los pagos; se ve en la pantalla de Gastos compartidos).
                    ],
                    tight=True,
                    spacing=6,
                ),
            ),
            actions=[ft.TextButton(content=ft.Text("Cerrar"), on_click=_cerrar_dialogo)],
            actions_alignment=ft.MainAxisAlignment.END,
        )
        page.show_dialog(dialogo)

    # ------------------------------------------------------------
    # ENTRY POINT
    # ------------------------------------------------------------
    # async: obtener_usuario_local() ahora usa ft.SharedPreferences (async
    # de verdad) en vez de la inexistente page.client_storage — ver
    # docstring de ui/components/usuario_local.py para el detalle completo
    # del bug corregido. _abrir_sin_hogar() le pasa este mismo _abrir_flujo
    # como on_listo, que abrir_dialogo_sin_hogar() ahora espera async.
    async def _abrir_flujo() -> None:
        usuario_local = await obtener_usuario_local(page)
        # El hogar por defecto (el primero) es el de más miembros — ver ordenar_hogares().
        mis_hogares = (
            ordenar_hogares(shared_expenses_service, shared_expenses_service.list_my_hogares(usuario_local))
            if usuario_local else []
        )
        if not mis_hogares:
            _abrir_sin_hogar(nombre_prellenado=usuario_local or "")
            return
        _abrir_cargar_gasto(usuario_local, mis_hogares)

    async def _on_click(e: ft.ControlEvent) -> None:
        if ya_compartido:
            _abrir_detalle(gasto_existente)
        else:
            await _abrir_flujo()

    icono = ft.IconButton(
        icon=ft.Icons.PEOPLE if ya_compartido else ft.Icons.PEOPLE_OUTLINE,
        icon_color=ft.Colors.PRIMARY if ya_compartido else ft.Colors.OUTLINE,
        tooltip="Gasto compartido (ya cargado)" if ya_compartido else "Compartir con hogar",
        on_click=_on_click,
    )
    return icono, ya_compartido
