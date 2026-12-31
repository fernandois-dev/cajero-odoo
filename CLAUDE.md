# cajero_odoo

App de caja en Python + PyQt6 para Odoo 17/18/19 (laloba.odoo.com es saas-18.2 o más nuevo, localización Chile).
Cobra los sale.order que crean los puntos de venta (`pos_odoo`, campo client_order_ref = nombre de caja)
creando pos.order en la sesión POS abierta: `create_from_ui` en Odoo 17, `sync_from_ui` en 18+ (se detecta la versión al entrar).
Diseño: pantalla única simple (cola de tarjetas + panel con Efectivo/Transferencia/Tarjeta y Boleta/Factura), un medio de pago por cobro o pago mixto (F4: varios medios, solo el efectivo da vuelto).

- Cierre de caja: `post_closing_cash_details` → `update_closing_control_state_session` → `close_session_from_ui`; apertura: `pos.session.create` + `set_opening_control` (17: `set_cashbox_pos`). Una sesión abierta antes de hoy se considera pendiente de cierre.
- Recibos en papel (control interno, un talonario y correlativo por punto de venta): `recibos.py`; la app propone el número, nunca bloquea el cobro por él.
- Planilla de ventas (Google Sheets, en uso real): `planilla.py` con gspread y cuenta de servicio; se anota después del cobro, con cola en `caja_recibos.jsonl`, y nunca se pisa una fila con datos. Probar solo en una copia.
- Cobro con la fecha de la venta (`charge(on_sale_date=True)`): pedidos de días anteriores ya pagados; usa `create_date` como `date_order` y `payment_date`. Nunca marcado por defecto.
- La lógica va en `caja_core.py` (sin Qt, probada con pytest); la UI en `caja_app.py`.
- Nunca preseleccionar ni fijar un medio de pago, ni cobrar en lote: cada cobro lo hace un cajero con su usuario.
- Interfaz y mensajes en español; nombres de código en inglés.
- Montos en pesos chilenos sin decimales.
- `.env` y `caja_auditoria.jsonl` no se versionan.
- Ejecutar pruebas: `pytest`.
- Versiones: tag `vX.Y.Z` en `fernandois-dev/cajero-odoo` (público) → Actions publica el Setup; la app se actualiza sola (`actualizador.py`).
- Config y logs de la app instalada: `%LOCALAPPDATA%\CajeroOdoo`.
