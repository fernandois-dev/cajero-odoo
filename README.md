# Cajero Odoo

App de escritorio (Python + PyQt6) para la caja única que cobra las cotizaciones
creadas en los puntos de venta de ferretería y frenos (app `pos_odoo`).

Reemplaza al procesador automático de `ws_pos_odoo`, que pagaba todo con un
medio fijo y se perdía la auditoría.

## Qué hace

Una sola pantalla:

- **Izquierda**: cotizaciones por cobrar en tarjetas (se actualizan solas), con
  chip de origen Ferretería / Frenos y filtro por punto de venta.
- **Derecha**: total grande, medio de pago **Efectivo / Transferencia / Tarjeta**
  (F1 · F2 · F3, nunca viene preseleccionado), vuelto si es efectivo, N° de
  operación opcional si es tarjeta o transferencia, **Boleta / Factura** y el
  botón **Cobrar** (Enter o F12).
- **Pago mixto** (F4): divide el cobro entre varios medios, por ejemplo
  $2.000 en efectivo y el resto con tarjeta. Cada fila tiene su monto y un
  botón **Resto** que completa lo que falta. Solo el efectivo puede dar vuelto.
- **Gasto menor** (F7): saca efectivo de la caja con monto y motivo (bolsas,
  encomienda…). Se descuenta del efectivo esperado. Queda contabilizado directo
  en la cuenta 410165 Papelería-Aseo-Gastos Diversos (`CAJA_CUENTA_GASTOS` para cambiarla);
  con la variable vacía queda como salida de efectivo del POS, en la cuenta transitoria del
  diario de caja, para que contabilidad la clasifique. En la misma ventana se
  ven los gastos de la caja abierta y se puede **quitar** uno ingresado por
  error: no se borra, se registra el movimiento contrario (queda el rastro).
- **Resumen del día** (F8, abajo a la izquierda): ventas de la sesión abierta,
  totales por medio de pago y efectivo que debería haber, sin cerrar la caja.
- **Cierre de caja** (abajo a la izquierda): muestra las ventas de la sesión, lo
  cobrado por medio de pago y cuánto efectivo debería haber; el cajero ingresa
  el efectivo contado y la app muestra si cuadra, sobra o falta. Al confirmar,
  cierra la sesión POS en Odoo (que contabiliza ventas, pagos y la diferencia).
  Después ofrece **abrir la caja** del día con el fondo inicial.
- Si la sesión quedó abierta de un día anterior, al entrar la app avisa y
  ofrece cerrarla antes de cobrar (se puede postergar; queda un aviso visible).

Sesión: la primera vez se entra con usuario y contraseña de Odoo; con
"Recordar en este equipo" quedan en el Administrador de credenciales de Windows
(no en archivos) y la app entra sola. "Cerrar sesión" olvida la contraseña para
cambiar de cajero.

Recibos: cada punto de venta tiene su talonario en papel con su correlativo. Al
abrir la caja se confirma el último número usado de cada uno (la app propone el
último registrado) y en cada cobro se propone el que sigue. Los clientes
pueden pagar en cualquier orden: los números que quedan atrás pasan a pendientes,
se eligen con un clic en el cobro y se listan al cerrar la caja. Solo pide confirmar
si el número se repite, falta o está lejos del que toca. Queda en
`caja_recibos.jsonl`, en el PC de la caja.

Planilla de ventas diarias: cada cobro (y cada recibo nulo) se anota solo en la
pestaña del día de la planilla de Google, en la fila de su folio. Si falta la
pestaña, la crea desde "Plantilla". Primero se cobra en Odoo y después se anota,
en segundo plano: sin internet la venta queda en cola y se reintenta. Nunca pisa
una fila con otros datos; esas ventas quedan para anotar a mano (aviso abajo a la
izquierda). En cada cobro se puede desmarcar "Anotar en la planilla" para anotarla
a mano. La app también lee los folios con monto de la planilla (hoy y el día
anterior): los anotados a mano cuentan como usados al proponer el que sigue. Se conecta en **Configuración**: enlace de la planilla y clave `.json`
de una cuenta de servicio de Google con la que se comparte la planilla como
Editor. La clave queda en `%LOCALAPPDATA%\CajeroOdoo\google_planilla.json`.

Ventas de días anteriores: si el pedido es de otro día, la confirmación del cobro
ofrece **"Ya se pagó el … : cobrar con esa fecha"** (nunca viene marcado). El pedido
POS y sus pagos quedan en Odoo con la fecha del pedido y no se anotan en la planilla
de hoy; el folio es opcional. El pago entra igual en la caja abierta: para no mezclar
el efectivo, cóbralas en una sesión aparte, abierta con fondo $0 después del cierre
del día. El asiento contable lleva la fecha en que se cierra esa sesión.

Auditoría: cada cajero entra con su usuario de Odoo y el pedido POS queda a su
nombre con el medio real; no deja cobrar dos veces; log local
`caja_auditoria.jsonl`. Funciona con Odoo 17, 18 y 19 (detecta la versión).

Los tres botones se asocian solos a los medios de pago de la sesión POS por su
nombre; si no calzan, fija los nombres en `.env` (`CAJA_METODO_EFECTIVO`,
`CAJA_METODO_TRANSFERENCIA`, `CAJA_METODO_TARJETA`).

## Requisitos

- Odoo 17 con Punto de Venta y una **sesión POS abierta** para la caja.
- Cada cajero: usuario de Odoo con permiso de Punto de Venta / Usuario.

## Instalar y ejecutar (Windows)

```bash
uv sync            # o: python -m venv .venv && .venv\Scripts\activate && pip install -r requirements-dev.txt
copy .env.example .env   # y ajusta CAJA_ORIGENES
uv run python caja_app.py
```

## Atajos

| Tecla | Acción |
|---|---|
| F1 · F2 · F3 | Efectivo · Transferencia · Tarjeta (en pago mixto, van al monto de ese medio) |
| F4 | Pago mixto / un solo medio |
| Enter / F12 | Cobrar |
| F5 | Actualizar la cola |
| F7 | Gasto menor |
| F8 | Resumen del día |
| F9 | Recibos: marcar uno nulo o corregir el número |

## Pruebas

```bash
uv run pytest
```

## Instalador para Windows

En el PC de desarrollo (una vez: `winget install JRSoftware.InnoSetup`):

```bat
build_caja.bat
```

Instala dependencias, corre las pruebas, compila con PyInstaller (`caja.spec`)
y arma `dist\installer\CajaOdoo-Setup-<versión>.exe` con Inno Setup
(`installer\caja.iss`). La versión sale de `pyproject.toml`.

En el PC de la caja, ejecutar el Setup (no pide administrador):

- Instala en `%LOCALAPPDATA%\Programs\Caja Odoo`, con acceso directo en el
  escritorio y en el menú Inicio, desinstalador y opción de abrir al iniciar Windows.
- Configuración: `%LOCALAPPDATA%\CajeroOdoo\.env` (menú Inicio >
  "Configuración de la caja"). El Setup la crea desde tu `.env` (sin
  `ODOO_USER`/`ODOO_PASSWORD`) y **no la pisa al actualizar**.
- Log de auditoría y de errores: `%LOCALAPPDATA%\CajeroOdoo\caja_auditoria.jsonl`
  y `caja.log`.
- Actualizar a mano: ejecutar el nuevo Setup encima.

## Publicar una versión (actualización automática)

El código vive en el repo público `fernandois-dev/cajero-odoo` (el `.env` no se sube).

```bash
git tag v0.2.0
git push origin v0.2.0
```

GitHub Actions (`.github/workflows/release.yml`) compila en Windows, arma
`CajaOdoo-Setup-0.2.0.exe` y crea el Release `v0.2.0`. Las cajas instaladas lo
detectan al abrirse (o al hacer clic en "Versión x.y.z" abajo a la izquierda),
muestran las novedades del Release y, con "Actualizar", descargan el Setup,
verifican su SHA-256, lo instalan en silencio y se vuelven a abrir.
La versión sale del tag; `caja_version.py` solo se usa en desarrollo.

## Archivos

```
build_caja.bat Compila y arma el instalador
caja.spec      Receta de PyInstaller
installer/     Script de Inno Setup
assets/        Ícono
actualizador.py Actualización desde GitHub Releases
.github/       Workflow que publica los Releases
caja_app.py    Interfaz PyQt6 (login, cola, panel de cobro)
caja_core.py   Lógica sin interfaz: pagos/vuelto, payload POS, servicio Odoo, auditoría
planilla.py    Escritura en la planilla de ventas diarias (gspread)
recibos.py     Correlativo de los talonarios de recibos
odoo_rpc.py    Cliente JSON-RPC de Odoo
tests/         Pruebas de la lógica con un Odoo falso
```
