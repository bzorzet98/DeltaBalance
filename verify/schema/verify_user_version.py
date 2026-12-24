"""
verify/schema/verify_user_version.py

Verifica el versionado del schema con PRAGMA user_version
(DatabaseManager.inicializar() + db/schema_migrations.py run_migrations(),
docs/DATA_MODEL_DECISIONS.md secciones 37, 38 y 39), contra DBs temporales —
nunca contra data/:

A. Base nueva (el archivo no existe): db/schema.sql + brokers + sync +
   seed, user_version = VERSION_SCHEMA (3), las 33 tablas, el seed anotado
   en sync_cambios (los brokers no), los triggers de sync (3 por tabla
   sincronizada) y ningún backup. Además: schema.sql solo (sin
   DatabaseManager) ya marca VERSION_SCHEMA.
B. Base existente en v0 (db/schema_v0.sql + db/seed_v0.sql + datos con la
   estructura vieja de presupuestos / ingresos_proyectados): UN backup ANTES
   de migrar, la cadena anterior convierte las tablas sin perder filas, la
   v2 borra las tablas sin uso, la v3 pasa a moneda_codigo, la v4 borra
   autotransferencias, la v5 simplifica gastos_compartidos y queda
   user_version = 5.
C. La foto y las migraciones (v0 → … → v5) dejan el MISMO schema: por cada
   tabla, mismas columnas en el mismo orden (nombre, tipo, NOT NULL,
   DEFAULT, PK) y mismas FKs; mismos índices, vistas y triggers. (Los CHECK
   no se comparan: PRAGMA no los expone.)
D. inicializar() otra vez sobre una base al día: ningún backup nuevo, sigue
   en la misma versión, run_migrations(conn, VERSION_SCHEMA) no hace nada.
E. Archivo creado vacío (como legacy_migration/migrar_a_uuid_pk.py
   crear_destino()): schema completo SIN seed, user_version = VERSION_SCHEMA.
F. Base con user_version mayor que VERSION_SCHEMA: inicializar() frena con
   RuntimeError y no toca la versión.
G. La marca va al final: una base v0 con ids enteros hace el backup, frena
   en la baseline (RuntimeError) y queda en user_version = 0.
H. v1 → v2: una base en v1 con una fila en cada tabla que se elimina (y un
   cambio de activo_objetivos pendiente en sync_cambios): backup ANTES de
   migrar (con las cuatro tablas y sus filas adentro), las cuatro tablas
   desaparecen, sync_cambios queda sin activo_objetivos, el resto de los
   datos sigue ahí, mismas tablas que una base nueva (sigue hasta v3).
I. v2 → v3: una base en v2 con datos en moneda_id (una transacción en USD,
   un saldo en USD, un movimiento sin moneda) y un cambio de cuentas_saldos
   pendiente en sync_cambios ('<cuenta>|2'): backup ANTES de migrar (en v2,
   con monedas.id), monedas con `codigo` de PK y sin id, ninguna tabla con
   moneda_id, cada fila con el código de su moneda (el NULL sigue NULL),
   la clave en sync_cambios pasa a '<cuenta>|USD', la vista
   vw_balance_cuentas da el saldo, el índice de transacciones está sobre
   moneda_codigo, el trigger de sync de cuentas_saldos anota la clave con
   el código, foreign_key_check vacío, mismas tablas que una base nueva.
J. v3 frena si una moneda tiene otro id que el que espera la sync
   (IDS_MONEDA_REMOTOS): RuntimeError, no se migra nada y queda en v2.
K. Sync (sync/sync_engine.py): la traducción codigo ↔ moneda_id en el
   borde — una fila sube con moneda_id, una bajada vuelve con
   moneda_codigo, y el uuid remoto de un saldo es el mismo que en v2.
L. v3 → v4: una base en v3 con una autotransferencia (dos transacciones
   y su vínculo): backup ANTES de migrar (en v3, con el vínculo adentro),
   la tabla autotransferencias desaparece con sus índices, sync_cambios
   queda sin ella, las dos transacciones siguen intactas, mismas tablas
   que una base nueva (sigue hasta v5).
M. v4 → v5: una base en v4 con gastos compartidos y sus pagos — un gasto
   con un pago parcial, uno NEGATIVO (reintegro mayor que la cuota) con un
   pago, uno saldado, uno en USD (con su transacción en la base) y un pago
   de un gasto que no existe: backup ANTES de migrar (en v4, con
   gasto_compartido_pagos), gastos_compartidos sin estado ni
   monto_pendiente_minor, gasto_compartido_pagos borrada (y lo suyo en
   sync_cambios), cada pago como fila 'manual' suelta con el mismo id, el
   pagador y la moneda de su gasto y signo opuesto al gasto, la moneda sale
   del origen (ARS si no está en la base), el pago huérfano no se convierte,
   el saldo del hogar y el de cada pagador iguales a los de antes, sin el
   índice sobre estado, add_manual_entry() funciona sobre la base migrada,
   foreign_key_check vacío, mismas tablas que una base nueva,
   user_version = 5.

Correlo con:
    python verify/schema/verify_user_version.py
"""

from pathlib import Path
import sqlite3
import sys
import tempfile
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from verify._dummy_db import SCHEMA_PATH, SEED_V0_PATH
from db.database import DatabaseManager
from services.gastos_compartidos_service import SharedExpensesService
from db.schema_migrations import (
    BROKERS_INICIALES,
    IDS_MONEDA_REMOTOS,
    MIGRACIONES_VERSIONADAS,
    SCHEMA_V0_PATH,
    TABLAS_ELIMINADAS_V2,
    TABLAS_SINCRONIZADAS,
    VERSION_SCHEMA,
    leer_version,
    marcar_version,
    run_migrations,
)

TABLAS_ESPERADAS = 31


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

    def tablas(conn) -> list[str]:
        return sorted(
            f[0] for f in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%';")
        )

    def objetos(conn, tipo: str) -> list[str]:
        return sorted(
            f[0] for f in conn.execute("SELECT name FROM sqlite_master WHERE type = ? AND name NOT LIKE 'sqlite_%';", (tipo,))
        )

    def backups(db_path: Path) -> set[Path]:
        return set(db_path.parent.glob(f"{db_path.stem}_backup_antes_migracion_v*.db"))

    def contar(conn, sql: str, params: tuple = ()) -> int:
        return conn.execute(sql, params).fetchone()[0]

    carpeta = Path(tempfile.mkdtemp(prefix="verify_user_version_"))
    print(f"Carpeta temporal: {carpeta}\n")

    # ============================================================
    print("=== A. Base nueva ===\n")
    # ============================================================
    path_nueva = carpeta / "nueva.db"
    manager_nueva = DatabaseManager(db_path=path_nueva)
    manager_nueva.inicializar()
    nueva = manager_nueva.conn
    caso("user_version = VERSION_SCHEMA", VERSION_SCHEMA, leer_version(nueva))
    caso(f"las {TABLAS_ESPERADAS} tablas", TABLAS_ESPERADAS, len(tablas(nueva)))
    caso("presupuestos nace con la estructura final (tipo, monto_real_minor)", True,
         {"tipo", "monto_real_minor"} <= {f[1] for f in nueva.execute("PRAGMA table_info(presupuestos);")})
    caso("seed: 'Caja Efectivo' existe", 1, contar(nueva, "SELECT COUNT(*) FROM cuentas WHERE nombre = 'Caja Efectivo';"))
    caso("brokers iniciales sembrados", len(BROKERS_INICIALES), contar(nueva, "SELECT COUNT(*) FROM brokers;"))
    caso("el seed quedó anotado en sync_cambios (categorías)", True,
         contar(nueva, "SELECT COUNT(*) FROM sync_cambios WHERE tabla = 'categorias';") > 0)
    caso("los brokers NO quedaron anotados en sync_cambios (como antes del versionado)", 0,
         contar(nueva, "SELECT COUNT(*) FROM sync_cambios WHERE tabla = 'brokers';"))
    caso("los triggers de sync (3 por tabla sincronizada)", 3 * len(TABLAS_SINCRONIZADAS),
         sum(1 for nombre in objetos(nueva, "trigger") if nombre.startswith("trg_sync_")))
    caso("una base nueva no hace backup", 0, len(backups(path_nueva)))
    caso("foreign_key_check vacío", [], [tuple(f) for f in nueva.execute("PRAGMA foreign_key_check;")])
    caso("ninguna de las tablas eliminadas en v2", [], [t for t in TABLAS_ELIMINADAS_V2 if t in tablas(nueva)])
    tablas_foto = tablas(nueva)
    solo_foto = sqlite3.connect(carpeta / "solo_schema.db")
    solo_foto.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    caso("schema.sql solo (sin DatabaseManager) ya marca user_version = VERSION_SCHEMA", VERSION_SCHEMA,
         leer_version(solo_foto))
    solo_foto.close()

    # ============================================================
    print("\n=== B. Base existente en v0 (baseline) ===\n")
    # ============================================================
    path_vieja = carpeta / "vieja.db"
    crudo = sqlite3.connect(path_vieja)
    crudo.executescript(SCHEMA_V0_PATH.read_text(encoding="utf-8"))
    crudo.executescript(SEED_V0_PATH.read_text(encoding="utf-8"))
    ars = crudo.execute("SELECT id FROM monedas WHERE codigo = 'ARS';").fetchone()[0]
    categoria = crudo.execute("SELECT id FROM categorias WHERE tipo = 'egreso' LIMIT 1;").fetchone()[0]
    crudo.execute(
        "INSERT INTO presupuestos (categoria_id, moneda_id, mes, anio, monto_estimado_minor) VALUES (?, ?, 9, 2026, 50000);",
        (categoria, ars),
    )
    crudo.execute(
        "INSERT INTO ingresos_proyectados (concepto, mes, anio, monto_estimado_minor, monto_percibido_minor, moneda_id) "
        "VALUES ('SUELDO', 9, 2026, 100000, 90000, ?);",
        (ars,),
    )
    crudo.commit()
    caso("la base de prueba arranca en user_version = 0", 0, leer_version(crudo))
    crudo.close()

    manager_vieja = DatabaseManager(db_path=path_vieja)
    manager_vieja.inicializar()
    vieja = manager_vieja.conn
    caso("hizo UN backup antes de migrar", 1, len(backups(path_vieja)))
    caso("… con el nombre de la versión de origen (v0)", True,
         all("_backup_antes_migracion_v0_" in p.name for p in backups(path_vieja)))
    respaldo = next(iter(backups(path_vieja)), None)
    if respaldo is not None:
        copia = sqlite3.connect(respaldo)
        caso("el backup es la base SIN migrar (presupuestos sin `tipo`, user_version 0)", (False, 0),
             ("tipo" in {f[1] for f in copia.execute("PRAGMA table_info(presupuestos);")}, leer_version(copia)))
        copia.close()
    caso("quedó en user_version = VERSION_SCHEMA", VERSION_SCHEMA, leer_version(vieja))
    caso(f"las {TABLAS_ESPERADAS} tablas", TABLAS_ESPERADAS, len(tablas(vieja)))
    presupuesto = vieja.execute("SELECT tipo, monto_estimado_minor FROM presupuestos;").fetchall()
    caso("el presupuesto viejo pasó como 'variable' con su estimado", [("variable", 50000)], [tuple(f) for f in presupuesto])
    ingreso = vieja.execute("SELECT concepto, monto_real_minor FROM ingresos_proyectados;").fetchall()
    caso("el ingreso viejo conserva lo percibido como monto_real_minor", [("SUELDO", 90000)], [tuple(f) for f in ingreso])
    caso("brokers iniciales sembrados", len(BROKERS_INICIALES), contar(vieja, "SELECT COUNT(*) FROM brokers;"))
    caso("foreign_key_check vacío", [], [tuple(f) for f in vieja.execute("PRAGMA foreign_key_check;")])

    # ============================================================
    print("\n=== C. La foto (schema.sql) y las migraciones desde v0 dejan el mismo schema ===\n")
    # ============================================================
    caso("mismas tablas", tablas(nueva), tablas(vieja))
    distintas = []
    for tabla in tablas(nueva):
        columnas_foto = [tuple(f)[1:6] for f in nueva.execute(f"PRAGMA table_info({tabla});")]
        columnas_baseline = [tuple(f)[1:6] for f in vieja.execute(f"PRAGMA table_info({tabla});")]
        fks_foto = sorted(tuple(f)[2:5] for f in nueva.execute(f"PRAGMA foreign_key_list({tabla});"))
        fks_baseline = sorted(tuple(f)[2:5] for f in vieja.execute(f"PRAGMA foreign_key_list({tabla});"))
        if columnas_foto != columnas_baseline or fks_foto != fks_baseline:
            distintas.append(tabla)
            print(f"   {tabla}:\n     foto:     {columnas_foto} {fks_foto}\n     baseline: {columnas_baseline} {fks_baseline}")
    caso("cada tabla: mismas columnas, en el mismo orden, y mismas FKs", [], distintas)
    caso("mismos índices", objetos(nueva, "index"), objetos(vieja, "index"))
    caso("mismas vistas", objetos(nueva, "view"), objetos(vieja, "view"))
    caso("mismos triggers", objetos(nueva, "trigger"), objetos(vieja, "trigger"))

    # ============================================================
    print("\n=== D. inicializar() otra vez (ya al día) ===\n")
    # ============================================================
    backups_antes = backups(path_vieja)
    manager_vieja.inicializar()
    caso("ningún backup nuevo", 0, len(backups(path_vieja) - backups_antes))
    caso("sigue en user_version = VERSION_SCHEMA", VERSION_SCHEMA, leer_version(vieja))
    caso("run_migrations(conn, VERSION_SCHEMA) no hace nada", VERSION_SCHEMA, run_migrations(vieja, VERSION_SCHEMA))
    caso("… y los datos siguen ahí", 1, contar(vieja, "SELECT COUNT(*) FROM presupuestos;"))
    manager_vieja.desconectar()
    manager_nueva.desconectar()

    # ============================================================
    print("\n=== E. Archivo creado vacío (sin seed) ===\n")
    # ============================================================
    path_vacia = carpeta / "vacia.db"
    path_vacia.touch()
    manager_vacia = DatabaseManager(db_path=path_vacia)
    manager_vacia.inicializar()
    vacia = manager_vacia.conn
    caso("schema completo", TABLAS_ESPERADAS, len(tablas(vacia)))
    caso("sin seed (ninguna categoría)", 0, contar(vacia, "SELECT COUNT(*) FROM categorias;"))
    caso("user_version = VERSION_SCHEMA", VERSION_SCHEMA, leer_version(vacia))
    caso("sin backup", 0, len(backups(path_vacia)))
    manager_vacia.desconectar()

    # ============================================================
    print("\n=== F. Base de una versión más nueva ===\n")
    # ============================================================
    path_futura = carpeta / "futura.db"
    manager_futura = DatabaseManager(db_path=path_futura)
    manager_futura.inicializar()
    manager_futura.conn.execute(f"PRAGMA user_version = {VERSION_SCHEMA + 1};")
    try:
        manager_futura.inicializar()
        caso("inicializar() frena con una versión más nueva", "RuntimeError", "no frenó")
    except RuntimeError as err:
        caso("inicializar() frena con una versión más nueva (RuntimeError)", True, "Actualizá la app" in str(err))
    caso("… y no toca la versión", VERSION_SCHEMA + 1, leer_version(manager_futura.conn))
    manager_futura.desconectar()

    # ============================================================
    print("\n=== G. La marca va al final: una baseline que falla deja v0 ===\n")
    # ============================================================
    path_enteros = carpeta / "enteros.db"
    crudo = sqlite3.connect(path_enteros)
    crudo.execute("CREATE TABLE transacciones (id INTEGER PRIMARY KEY AUTOINCREMENT, concepto TEXT);")
    crudo.commit()
    crudo.close()
    manager_enteros = DatabaseManager(db_path=path_enteros)
    try:
        manager_enteros.inicializar()
        caso("una base con ids enteros frena la baseline", "RuntimeError", "no frenó")
    except RuntimeError as err:
        caso("una base con ids enteros frena la baseline (y dice qué correr)", True, "migrar_a_uuid_pk.py" in str(err))
    caso("el backup se hizo ANTES de intentar migrar", 1, len(backups(path_enteros)))
    caso("queda en user_version = 0 (sin marca)", 0, leer_version(manager_enteros.conn))
    manager_enteros.desconectar()

    # ============================================================
    print("\n=== H. v1 → v2: se eliminan las tablas sin uso ===\n")
    # ============================================================
    # Una base en v1: schema_v0.sql + seed_v0.sql + la baseline (la
    # migración 1 de verdad), marcada a mano en 1 — sin pasar por
    # inicializar(), que la llevaría directo a la última versión.
    path_v1 = carpeta / "v1.db"
    crudo = sqlite3.connect(path_v1)
    crudo.executescript(SCHEMA_V0_PATH.read_text(encoding="utf-8"))
    crudo.executescript(SEED_V0_PATH.read_text(encoding="utf-8"))
    MIGRACIONES_VERSIONADAS[1](crudo)
    marcar_version(crudo, 1)
    caso("la base de prueba arranca en user_version = 1", 1, leer_version(crudo))
    caso("… con las cuatro tablas que elimina la v2", list(TABLAS_ELIMINADAS_V2),
         [t for t in TABLAS_ELIMINADAS_V2 if t in tablas(crudo)])

    ars = crudo.execute("SELECT id FROM monedas WHERE codigo = 'ARS';").fetchone()[0]
    usd = crudo.execute("SELECT id FROM monedas WHERE codigo = 'USD';").fetchone()[0]
    caja = crudo.execute("SELECT id FROM cuentas WHERE nombre = 'Caja Efectivo';").fetchone()[0]
    resumen, activo, objetivo = (str(uuid.uuid4()) for _ in range(3))
    crudo.execute(
        "INSERT INTO tipos_cambio (fecha, moneda_origen_id, moneda_destino_id, tasa_minor) VALUES ('2026-09-01', ?, ?, 14000000);",
        (usd, ars),
    )
    crudo.execute("INSERT INTO indices_inflacion (mes, anio, valor_indice) VALUES (9, 2026, 100.0);")
    crudo.execute(
        "INSERT INTO resumenes_tarjeta (id, cuenta_id, mes, anio, monto_total_pagado_minor) VALUES (?, ?, 9, 2026, 0);",
        (resumen, caja),
    )
    crudo.execute(
        "INSERT INTO resumen_cargos_extra (resumen_id, concepto, tipo, monto_minor) VALUES (?, 'CARGO OTRO', 'otro', 100);",
        (resumen,),
    )
    crudo.execute("INSERT INTO activos_financieros (id, nombre, tipo, moneda_id) VALUES (?, 'FCI', 'fci', ?);", (activo, ars))
    crudo.execute("INSERT INTO objetivos_ahorro (id, nombre) VALUES (?, 'MOTO');", (objetivo,))
    crudo.execute(
        "INSERT INTO activo_objetivos (activo_id, objetivo_id, porcentaje) VALUES (?, ?, 50.0);", (activo, objetivo),
    )
    # Un cambio pendiente de subir, como lo dejaba el trigger de sync de v1.
    crudo.execute(
        "INSERT OR REPLACE INTO sync_cambios (tabla, clave, operacion, modificado_en) "
        "VALUES ('activo_objetivos', 'pendiente', 'guardado', '2026-09-01 10:00:00.000');",
    )
    crudo.commit()
    crudo.close()

    manager_v1 = DatabaseManager(db_path=path_v1)
    manager_v1.inicializar()
    v2 = manager_v1.conn
    caso("hizo UN backup antes de migrar", 1, len(backups(path_v1)))
    caso("… con el nombre de la versión de origen (v1)", True,
         all("_backup_antes_migracion_v1_" in p.name for p in backups(path_v1)))
    respaldo = next(iter(backups(path_v1)), None)
    if respaldo is not None:
        copia = sqlite3.connect(respaldo)
        caso("el backup tiene las cuatro tablas con su fila (v1, sin migrar)", ([1, 1, 1, 1], 1), (
            [contar(copia, f"SELECT COUNT(*) FROM {t};") for t in TABLAS_ELIMINADAS_V2], leer_version(copia),
        ))
        copia.close()
    caso("quedó en user_version = VERSION_SCHEMA (pasó por v2 y siguió)", VERSION_SCHEMA, leer_version(v2))
    caso("las cuatro tablas ya no existen", [], [t for t in TABLAS_ELIMINADAS_V2 if t in tablas(v2)])
    caso("… ni sus índices", [], [i for i in objetos(v2, "index") if any(t in i for t in TABLAS_ELIMINADAS_V2)])
    caso("… ni triggers de sync de activo_objetivos", [], [t for t in objetos(v2, "trigger") if "activo_objetivos" in t])
    caso("sync_cambios sin anotaciones de activo_objetivos", 0,
         contar(v2, "SELECT COUNT(*) FROM sync_cambios WHERE tabla = 'activo_objetivos';"))
    caso("el resto de los datos sigue ahí (resumen, activo, objetivo)", (1, 1, 1), (
        contar(v2, "SELECT COUNT(*) FROM resumenes_tarjeta WHERE id = ?;", (resumen,)),
        contar(v2, "SELECT COUNT(*) FROM activos_financieros WHERE id = ?;", (activo,)),
        contar(v2, "SELECT COUNT(*) FROM objetivos_ahorro WHERE id = ?;", (objetivo,)),
    ))
    caso("mismas tablas que una base nueva", tablas_foto, tablas(v2))
    caso("foreign_key_check vacío", [], [tuple(f) for f in v2.execute("PRAGMA foreign_key_check;")])
    manager_v1.desconectar()

    def base_en_v2(nombre: str) -> sqlite3.Connection:
        """schema_v0.sql + seed_v0.sql + las migraciones 1 y 2 de verdad, marcada en 2 — sin pasar por inicializar()."""
        conn = sqlite3.connect(carpeta / nombre)
        conn.executescript(SCHEMA_V0_PATH.read_text(encoding="utf-8"))
        conn.executescript(SEED_V0_PATH.read_text(encoding="utf-8"))
        MIGRACIONES_VERSIONADAS[1](conn)
        MIGRACIONES_VERSIONADAS[2](conn)
        marcar_version(conn, 2)
        return conn

    def columnas(conn, tabla: str) -> list[str]:
        return [f[1] for f in conn.execute(f"PRAGMA table_info({tabla});")]

    # ============================================================
    print("\n=== I. v2 → v3: monedas por código ===\n")
    # ============================================================
    path_v2 = carpeta / "v2.db"
    crudo = base_en_v2(path_v2.name)
    caso("la base de prueba arranca en user_version = 2, con monedas.id", (2, True),
         (leer_version(crudo), "id" in columnas(crudo, "monedas")))
    ids = {codigo: moneda_id for moneda_id, codigo in crudo.execute("SELECT id, codigo FROM monedas;")}
    caja = crudo.execute("SELECT id FROM cuentas WHERE nombre = 'Caja Efectivo';").fetchone()[0]
    categoria = crudo.execute("SELECT id FROM categorias WHERE tipo = 'egreso' LIMIT 1;").fetchone()[0]
    transaccion, activo, movimiento = (str(uuid.uuid4()) for _ in range(3))
    # El trigger de sync (creado por la baseline) anota la clave con el id: '<caja>|2'.
    crudo.execute(
        "INSERT INTO cuentas_saldos (cuenta_id, moneda_id, saldo_inicial_minor) VALUES (?, ?, 50000);", (caja, ids["USD"]),
    )
    crudo.execute(
        "INSERT INTO transacciones (id, fecha, concepto, cuenta_id, categoria_id, moneda_id, tipo_movimiento, monto_minor) "
        "VALUES (?, '2026-09-10', 'COMPRA EN USD', ?, ?, ?, 'egreso', 10000);",
        (transaccion, caja, categoria, ids["USD"]),
    )
    crudo.execute("INSERT INTO activos_financieros (id, nombre, tipo, moneda_id) VALUES (?, 'CEDEAR', 'cedear', ?);", (activo, ids["ARS"]))
    crudo.execute(
        "INSERT INTO movimientos_activo (id, activo_id, tipo, fecha, monto_total_minor, moneda_id) "
        "VALUES (?, ?, 'compra', '2026-09-11', 7000, NULL);",
        (movimiento, activo),
    )
    crudo.commit()
    clave_vieja, clave_nueva = f"{caja}|{ids['USD']}", f"{caja}|USD"
    caso("sync_cambios tiene el saldo con la clave vieja ('<caja>|2')", 1,
         contar(crudo, "SELECT COUNT(*) FROM sync_cambios WHERE tabla = 'cuentas_saldos' AND clave = ?;", (clave_vieja,)))
    crudo.close()

    manager_v2 = DatabaseManager(db_path=path_v2)
    manager_v2.inicializar()
    v3 = manager_v2.conn
    caso("hizo UN backup antes de migrar", 1, len(backups(path_v2)))
    caso("… con el nombre de la versión de origen (v2)", True,
         all("_backup_antes_migracion_v2_" in p.name for p in backups(path_v2)))
    respaldo = next(iter(backups(path_v2)), None)
    if respaldo is not None:
        copia = sqlite3.connect(respaldo)
        caso("el backup es la base en v2 (monedas con id, transacciones con moneda_id)", (2, True, True), (
            leer_version(copia), "id" in columnas(copia, "monedas"), "moneda_id" in columnas(copia, "transacciones"),
        ))
        copia.close()
    caso("quedó en user_version = VERSION_SCHEMA (pasó por v3 y siguió)", VERSION_SCHEMA, leer_version(v3))
    caso("monedas: codigo, simbolo, decimales — sin id", ["codigo", "simbolo", "decimales"], columnas(v3, "monedas"))
    caso("… con `codigo` de PRIMARY KEY", ["codigo"],
         [f[1] for f in v3.execute("PRAGMA table_info(monedas);") if f[5]])
    caso("las 7 monedas siguen ahí", sorted(IDS_MONEDA_REMOTOS), sorted(f[0] for f in v3.execute("SELECT codigo FROM monedas;")))
    caso("ninguna tabla con moneda_id", [], [t for t in tablas(v3) if "moneda_id" in columnas(v3, t)])
    caso("la transacción quedó en USD (moneda_codigo), monto intacto", ("USD", 10000),
         tuple(v3.execute("SELECT moneda_codigo, monto_minor FROM transacciones WHERE id = ?;", (transaccion,)).fetchone()))
    caso("los saldos de Caja: ARS (seed) y USD (500.00)", [("ARS", 0), ("USD", 50000)], [
        tuple(f) for f in v3.execute(
            "SELECT moneda_codigo, saldo_inicial_minor FROM cuentas_saldos WHERE cuenta_id = ? ORDER BY moneda_codigo;", (caja,),
        )
    ])
    caso("el activo quedó en ARS y el movimiento sin moneda sigue sin moneda", ("ARS", None), (
        v3.execute("SELECT moneda_codigo FROM activos_financieros WHERE id = ?;", (activo,)).fetchone()[0],
        v3.execute("SELECT moneda_codigo FROM movimientos_activo WHERE id = ?;", (movimiento,)).fetchone()[0],
    ))
    caso("FK de transacciones.moneda_codigo → monedas(codigo)", [("monedas", "moneda_codigo", "codigo")],
         [tuple(f)[2:5] for f in v3.execute("PRAGMA foreign_key_list(transacciones);") if tuple(f)[2] == "monedas"])
    caso("sync_cambios: la clave del saldo pasó a '<caja>|USD'", (0, 1), (
        contar(v3, "SELECT COUNT(*) FROM sync_cambios WHERE tabla = 'cuentas_saldos' AND clave = ?;", (clave_vieja,)),
        contar(v3, "SELECT COUNT(*) FROM sync_cambios WHERE tabla = 'cuentas_saldos' AND clave = ?;", (clave_nueva,)),
    ))
    caso("vw_balance_cuentas: Caja en USD = 500.00 − 100.00", 40000, v3.execute(
        "SELECT saldo_minor FROM vw_balance_cuentas WHERE cuenta_id = ? AND moneda = 'USD';", (caja,),
    ).fetchone()[0])
    caso("idx_transacciones_moneda está sobre moneda_codigo", ["moneda_codigo"],
         [f[2] for f in v3.execute("PRAGMA index_info(idx_transacciones_moneda);")])
    v3.execute("DELETE FROM sync_cambios WHERE tabla = 'cuentas_saldos';")
    v3.execute("UPDATE cuentas_saldos SET saldo_inicial_minor = 60000 WHERE cuenta_id = ? AND moneda_codigo = 'USD';", (caja,))
    v3.commit()
    caso("el trigger de sync de cuentas_saldos anota la clave con el código", [clave_nueva],
         [f[0] for f in v3.execute("SELECT clave FROM sync_cambios WHERE tabla = 'cuentas_saldos';")])
    caso("mismas tablas que una base nueva", tablas_foto, tablas(v3))
    caso("foreign_key_check vacío", [], [tuple(f) for f in v3.execute("PRAGMA foreign_key_check;")])
    caso("PRAGMA foreign_keys sigue ON después de la migración", 1, v3.execute("PRAGMA foreign_keys;").fetchone()[0])
    manager_v2.desconectar()

    # ============================================================
    print("\n=== J. v3 frena si una moneda tiene otro id que el de la sync ===\n")
    # ============================================================
    path_mal = carpeta / "ids_distintos.db"
    crudo = base_en_v2(path_mal.name)
    crudo.execute("UPDATE monedas SET id = 99 WHERE codigo = 'BRL';")
    crudo.commit()
    crudo.close()
    manager_mal = DatabaseManager(db_path=path_mal)
    try:
        manager_mal.inicializar()
        caso("inicializar() frena", "RuntimeError", "no frenó")
    except RuntimeError as err:
        caso("inicializar() frena (RuntimeError que nombra la moneda)", True, "BRL" in str(err))
    caso("… queda en user_version = 2", 2, leer_version(manager_mal.conn))
    caso("… sin migrar nada (monedas con id, transacciones con moneda_id)", (True, True), (
        "id" in columnas(manager_mal.conn, "monedas"), "moneda_id" in columnas(manager_mal.conn, "transacciones"),
    ))
    manager_mal.desconectar()

    # ============================================================
    print("\n=== K. Sync: codigo ↔ moneda_id en el borde ===\n")
    # ============================================================
    try:
        from sync import sync_engine
    except ImportError as err:  # dependencias de sync/ (postgrest, keyring…) no instaladas
        print(f"(Se saltea: no se pudo importar sync/sync_engine.py — {err})")
    else:
        cuenta = str(uuid.uuid4())
        caso("uuid remoto de un saldo: el mismo que en v2 ('<cuenta>|2')",
             sync_engine.uuid_compuesto("cuentas_saldos", f"{cuenta}|2"),
             sync_engine.uuid_remoto("cuentas_saldos", f"{cuenta}|USD"))
        caso("al subir: moneda_codigo → moneda_id",
             {"id": "x", "moneda_id": 2},
             sync_engine._monedas_a_remoto({"id": "x", "moneda_codigo": "USD"}))
        caso("al subir: moneda_codigo NULL → moneda_id NULL",
             {"moneda_id": None}, sync_engine._monedas_a_remoto({"moneda_codigo": None}))
        bajada = sync_engine._normalizar_remota(
            "cuentas_saldos", {"datos": '{"cuenta_id": "%s", "moneda_id": 2, "saldo_inicial_minor": 5}' % cuenta},
        )
        caso("al bajar: moneda_id → moneda_codigo, y la clave local con el código",
             ({"cuenta_id": cuenta, "moneda_codigo": "USD", "saldo_inicial_minor": 5}, f"{cuenta}|USD"),
             (bajada["datos"], bajada["clave_local"]))
        caso("al bajar: un id desconocido queda sin traducir (guardar_fila() lo rechaza)",
             {"moneda_id": 42}, sync_engine._monedas_a_local({"moneda_id": 42}))

    # ============================================================
    print("\n=== L. v3 → v4: se elimina autotransferencias ===\n")
    # ============================================================
    # Una base en v3: la de base_en_v2() + la migración 3 de verdad, marcada
    # a mano en 3 — sin pasar por inicializar(), que la llevaría a v4.
    path_v3 = carpeta / "v3.db"
    crudo = base_en_v2(path_v3.name)
    MIGRACIONES_VERSIONADAS[3](crudo)
    marcar_version(crudo, 3)
    caso("la base de prueba arranca en user_version = 3, con autotransferencias", (3, True),
         (leer_version(crudo), "autotransferencias" in tablas(crudo)))
    caja = crudo.execute("SELECT id FROM cuentas WHERE nombre = 'Caja Efectivo';").fetchone()[0]
    categoria = crudo.execute(
        "SELECT id FROM categorias WHERE categoria_principal = 'MOVIMIENTO CAPITAL' AND subcategoria = 'AUTOTRANSFERENCIA';"
    ).fetchone()[0]
    banco, salida, entrada = (str(uuid.uuid4()) for _ in range(3))
    crudo.execute("INSERT INTO cuentas (id, nombre, tipo) VALUES (?, 'BANCO', 'debito');", (banco,))
    for transaccion_id, cuenta, tipo in ((salida, caja, "egreso"), (entrada, banco, "ingreso")):
        crudo.execute(
            "INSERT INTO transacciones (id, fecha, concepto, cuenta_id, categoria_id, moneda_codigo, tipo_movimiento, "
            "monto_minor, tag) VALUES (?, '2026-09-20', 'TRANSFERENCIA', ?, ?, 'ARS', ?, 25000, 'autotransferencia');",
            (transaccion_id, cuenta, categoria, tipo),
        )
    crudo.execute(
        "INSERT INTO autotransferencias (transaccion_salida_id, transaccion_entrada_id) VALUES (?, ?);", (salida, entrada),
    )
    # La tabla nunca se sincronizó; una anotación suelta igual tiene que irse.
    crudo.execute(
        "INSERT OR REPLACE INTO sync_cambios (tabla, clave, operacion, modificado_en) "
        "VALUES ('autotransferencias', 'suelta', 'guardado', '2026-09-20 10:00:00.000');",
    )
    crudo.commit()
    crudo.close()

    manager_v3 = DatabaseManager(db_path=path_v3)
    manager_v3.inicializar()
    v4 = manager_v3.conn
    caso("hizo UN backup antes de migrar", 1, len(backups(path_v3)))
    caso("… con el nombre de la versión de origen (v3)", True,
         all("_backup_antes_migracion_v3_" in p.name for p in backups(path_v3)))
    respaldo = next(iter(backups(path_v3)), None)
    if respaldo is not None:
        copia = sqlite3.connect(respaldo)
        caso("el backup es la base en v3, con el vínculo adentro", (3, 1),
             (leer_version(copia), contar(copia, "SELECT COUNT(*) FROM autotransferencias;")))
        copia.close()
    caso("quedó en user_version = VERSION_SCHEMA (pasó por v4 y siguió)", VERSION_SCHEMA, leer_version(v4))
    caso("la tabla autotransferencias ya no existe", False, "autotransferencias" in tablas(v4))
    caso("… ni sus índices", [], [i for i in objetos(v4, "index") if "autotransferencias" in i])
    caso("sync_cambios sin anotaciones de autotransferencias", 0,
         contar(v4, "SELECT COUNT(*) FROM sync_cambios WHERE tabla = 'autotransferencias';"))
    caso("las dos transacciones siguen intactas (tipo, cuenta, monto, tag)", [
        ("egreso", caja, 25000, "autotransferencia"), ("ingreso", banco, 25000, "autotransferencia"),
    ], [
        tuple(v4.execute(
            "SELECT tipo_movimiento, cuenta_id, monto_minor, tag FROM transacciones WHERE id = ?;", (transaccion_id,),
        ).fetchone())
        for transaccion_id in (salida, entrada)
    ])
    caso("mismas tablas que una base nueva", tablas_foto, tablas(v4))
    caso("foreign_key_check vacío", [], [tuple(f) for f in v4.execute("PRAGMA foreign_key_check;")])
    manager_v3.desconectar()

    # ============================================================
    print("\n=== M. v4 → v5: los pagos de gastos compartidos pasan a ser filas ===\n")
    # ============================================================
    # Una base en v4: base_en_v2() + las migraciones 3 y 4 de verdad,
    # marcada a mano en 4 — sin pasar por inicializar(), que la llevaría a v5.
    path_v4 = carpeta / "v4.db"
    crudo = base_en_v2(path_v4.name)
    MIGRACIONES_VERSIONADAS[3](crudo)
    MIGRACIONES_VERSIONADAS[4](crudo)
    marcar_version(crudo, 4)
    caso("la base de prueba arranca en user_version = 4, con gasto_compartido_pagos y estado", (4, True, True), (
        leer_version(crudo), "gasto_compartido_pagos" in tablas(crudo), "estado" in columnas(crudo, "gastos_compartidos"),
    ))
    categoria = crudo.execute("SELECT id FROM categorias WHERE tipo = 'egreso' LIMIT 1;").fetchone()[0]
    hogar, gasto_a, gasto_b, gasto_c, gasto_d, pago_a, pago_b, pago_c, pago_d, pago_suelto = (str(uuid.uuid4()) for _ in range(10))
    # D es el único gasto con su origen en esta base: una transacción en USD.
    tx_usd = str(uuid.uuid4())
    crudo.execute(
        "INSERT INTO transacciones (id, fecha, concepto, cuenta_id, categoria_id, moneda_codigo, tipo_movimiento, monto_minor) "
        "VALUES (?, '2026-08-01', 'HOTEL EN USD', (SELECT id FROM cuentas WHERE nombre = 'Caja Efectivo'), ?, 'USD', 'egreso', 5000);",
        (tx_usd, categoria),
    )
    crudo.execute("INSERT INTO hogares (id, codigo_invitacion, nombre) VALUES (?, 'CASA01', 'CASA');", (hogar,))
    for miembro in ("BRUNO", "NOE"):
        crudo.execute("INSERT INTO hogar_miembros (hogar_id, usuario_local) VALUES (?, ?);", (hogar, miembro))
    # (id, pagador, adeudado, pendiente guardado, estado): A pagó BRUNO 1000 y le pagaron 400; B es NEGATIVO
    # (BRUNO debe 500 — reintegro mayor que la cuota) y pagó 300; C pagó NOE 700 y quedó saldado;
    # D pagó BRUNO USD 50 y le pagaron 20.
    for gasto_id, pagador, adeudado, pendiente, estado, origen in (
        (gasto_a, "BRUNO", 100000, 60000, "pendiente", str(uuid.uuid4())),
        (gasto_b, "BRUNO", -50000, -20000, "pendiente", str(uuid.uuid4())),
        (gasto_c, "NOE", 70000, 0, "saldado", str(uuid.uuid4())),
        (gasto_d, "BRUNO", 5000, 3000, "pendiente", tx_usd),
    ):
        crudo.execute(
            "INSERT INTO gastos_compartidos (id, hogar_id, pagador, origen_tipo, origen_id, categoria_id, monto_base_minor, "
            "coeficiente_deuda, monto_adeudado_minor, fecha, estado, monto_pendiente_minor, sincronizado_en) "
            "VALUES (?, ?, ?, 'transaccion', ?, ?, ?, 100, ?, '2026-08-01', ?, ?, '2026-08-02 10:00:00');",
            (gasto_id, hogar, pagador, origen, categoria, adeudado, adeudado, estado, pendiente),
        )
    # Las migraciones dejaron foreign_keys = ON en esta conexión: se apagan
    # para poder armar el pago de un gasto que no existe.
    crudo.commit()
    crudo.execute("PRAGMA foreign_keys = OFF;")
    for pago_id, gasto_id, monto, notas in (
        (pago_a, gasto_a, 40000, "TRANSFERENCIA"), (pago_b, gasto_b, 30000, None), (pago_c, gasto_c, 70000, None),
        (pago_d, gasto_d, 2000, None),
        (pago_suelto, str(uuid.uuid4()), 1000, "SIN GASTO"),
    ):
        crudo.execute(
            "INSERT INTO gasto_compartido_pagos (id, gasto_compartido_id, monto_aplicado_minor, tipo_pago, notas, fecha) "
            "VALUES (?, ?, ?, 'transaccion', ?, '2026-08-15');",
            (pago_id, gasto_id, monto, notas),
        )
    # Un pago pendiente de subir, como lo dejaba su trigger de sync en v4 (esta
    # base la armó el código actual, que ya no crea triggers para la tabla).
    crudo.execute(
        "INSERT OR REPLACE INTO sync_cambios (tabla, clave, operacion, modificado_en) "
        "VALUES ('gasto_compartido_pagos', ?, 'guardado', '2026-08-15 10:00:00.000');",
        (pago_a,),
    )
    crudo.commit()
    saldo_antes = contar(crudo, "SELECT saldo_neto_minor FROM vw_saldo_neto_hogar WHERE hogar_id = ?;", (hogar,))
    por_pagador_antes = [tuple(x) for x in crudo.execute(
        "SELECT pagador, SUM(monto_pendiente_minor) FROM gastos_compartidos GROUP BY pagador ORDER BY pagador;")]
    crudo.close()

    manager_v4 = DatabaseManager(db_path=path_v4)
    manager_v4.inicializar()
    v5 = manager_v4.conn
    caso("hizo UN backup antes de migrar", 1, len(backups(path_v4)))
    caso("… con el nombre de la versión de origen (v4)", True,
         all("_backup_antes_migracion_v4_" in p.name for p in backups(path_v4)))
    respaldo = next(iter(backups(path_v4)), None)
    if respaldo is not None:
        copia = sqlite3.connect(respaldo)
        caso("el backup es la base en v4, con los 5 pagos", (4, 5),
             (leer_version(copia), contar(copia, "SELECT COUNT(*) FROM gasto_compartido_pagos;")))
        copia.close()
    caso("quedó en user_version = 5", 5, leer_version(v5))
    caso("gasto_compartido_pagos ya no existe", False, "gasto_compartido_pagos" in tablas(v5))
    caso("gastos_compartidos sin estado ni monto_pendiente_minor", [],
         [c for c in columnas(v5, "gastos_compartidos") if c in ("estado", "monto_pendiente_minor")])
    caso("sync_cambios sin anotaciones de gasto_compartido_pagos", 0,
         contar(v5, "SELECT COUNT(*) FROM sync_cambios WHERE tabla = 'gasto_compartido_pagos';"))

    def fila_pago(pago_id: str):
        fila = v5.execute(
            "SELECT origen_tipo, origen_id, hogar_id, pagador, categoria_id, moneda_codigo, monto_base_minor, "
            "coeficiente_deuda, monto_adeudado_minor, fecha, descripcion, sincronizado_en FROM gastos_compartidos WHERE id = ?;", (pago_id,),
        ).fetchone()
        return tuple(fila) if fila is not None else None

    caso("pago de A: fila 'manual' SUELTA con el MISMO id, pagador del gasto, ARS, −400.00, coef 100, sus notas",
         ("manual", None, hogar, "BRUNO", None, "ARS", -40000, 100.0, -40000, "2026-08-15", "TRANSFERENCIA", None),
         fila_pago(pago_a))
    caso("pago de B (gasto NEGATIVO), sin notas: fila POSITIVA +300.00 (achica la deuda), descripción 'PAGO'",
         ("manual", None, hogar, "BRUNO", None, "ARS", 30000, 100.0, 30000, "2026-08-15", "PAGO", None), fila_pago(pago_b))
    caso("pago de C (de NOE): pagador NOE, −700.00",
         ("manual", None, hogar, "NOE", None, "ARS", -70000, 100.0, -70000, "2026-08-15", "PAGO", None), fila_pago(pago_c))
    caso("pago de D: en USD, como su gasto, −20.00",
         ("manual", None, hogar, "BRUNO", None, "USD", -2000, 100.0, -2000, "2026-08-15", "PAGO", None), fila_pago(pago_d))
    caso("el pago de un gasto que no existe no se convierte", None, fila_pago(pago_suelto))
    caso("moneda de cada gasto: ARS por defecto si el origen no está (y conserva sincronizado_en); la del origen si está (y se vuelve a subir)",
         [("ARS", "2026-08-02 10:00:00")] * 3 + [("USD", None)], [
             tuple(v5.execute("SELECT moneda_codigo, sincronizado_en FROM gastos_compartidos WHERE id = ?;", (g,)).fetchone())
             for g in (gasto_a, gasto_b, gasto_c, gasto_d)
         ])
    caso("los gastos conservan su monto, su origen_tipo y su categoría",
         [("transaccion", categoria, m) for m in (100000, -50000, 70000, 5000)], [
             tuple(v5.execute(
                 "SELECT origen_tipo, categoria_id, monto_adeudado_minor FROM gastos_compartidos WHERE id = ?;", (g,)).fetchone())
             for g in (gasto_a, gasto_b, gasto_c, gasto_d)
         ])
    caso("saldo de cada pagador = lo que tenía pendiente en v4", por_pagador_antes, [tuple(x) for x in v5.execute(
        "SELECT pagador, SUM(monto_adeudado_minor) FROM gastos_compartidos GROUP BY pagador ORDER BY pagador;")])
    caso("saldo del hogar (vw_saldo_neto_hogar) igual que antes de migrar", saldo_antes,
         contar(v5, "SELECT saldo_neto_minor FROM vw_saldo_neto_hogar WHERE hogar_id = ?;", (hogar,)))
    caso("sin el índice sobre estado ni el de gasto_compartido_pagos", [],
         [i for i in objetos(v5, "index") if i in ("idx_gastos_compartidos_estado", "idx_gasto_compartido_pagos_gasto")])
    caso("conserva los índices y triggers de gastos_compartidos", True, {
        "idx_gastos_compartidos_hogar", "idx_gastos_compartidos_origen",
    } <= set(objetos(v5, "index")) and {
        "trg_gastos_compartidos_updated", "trg_sync_gastos_compartidos_insert",
    } <= set(objetos(v5, "trigger")))
    servicio = SharedExpensesService(manager_v4)
    servicio.add_manual_entry(hogar, "BRUNO", -60000, "ARS", "2026-09-01")
    caso("add_manual_entry() sobre la base migrada: el saldo baja 600.00", saldo_antes - 60000,
         servicio.get_net_balance(hogar)["saldo_neto_minor"])
    caso("list_shared_expenses() lista los 4 gastos, sus 4 pagos y el nuevo", 9, len(servicio.list_shared_expenses(hogar)))
    caso("mismas tablas que una base nueva", tablas_foto, tablas(v5))
    caso("foreign_key_check vacío", [], [tuple(f) for f in v5.execute("PRAGMA foreign_key_check;")])
    manager_v4.desconectar()

    print(f"\n{casos_ok}/{casos_total} casos OK")
    print(f"(Las bases de prueba y sus backups quedan en {carpeta} — no es data/.)")


if __name__ == "__main__":
    main()
