# bl_afip_status

Repositorio BlackLabs para el estado de servicio de ARCA/AFIP en Odoo 18: monitoreo, degradación controlada de la
facturación electrónica, custodia de cada CAE y facturas en espera en el Punto de venta.

## Módulos incluidos

- **bl_afip_status** (18.0.1.4.0): módulo principal. Estado de WSAA y WSFE, incidentes, pastilla en la barra superior,
  freno de *Validar* con ARCA caído, custodia de CAE y búsqueda de comprobantes que ARCA autorizó y Odoo no tiene.
- **bl_afip_status_pos** (18.0.1.1.0): complemento para el Punto de venta. Se instala solo si el Punto de venta está
  instalado; si el Punto de venta se instala después, se habilita automáticamente.
- **bl_afip_status_sale**: puente opcional que consulta a ARCA al crear una orden de venta.

## Requisitos

- Odoo 18.
- Dependencia fiscal: `l10n_ar_afipws_fe` (adhoc).

## Qué hace

### Estado de ARCA sin consultas de más

- Una sola consulta de estado compartida por la pastilla del sistema y la de la caja: no se pisan entre sí.
- Con ARCA operativo, el estado se renueva cada cierto tiempo (configurable); con ARCA caído, la tarea de recuperación
  vuelve a probar cada minuto y se apaga sola cuando el servicio vuelve.
- Si ARCA responde, pero lento, se enciende **ARCA ALERTA** (umbral configurable).
- Al facturar no se hace una consulta aparte: el freno lee el estado guardado.

### Registro de cortes de ARCA

- Cada corte real de ARCA queda registrado: cuándo empezó y terminó, cuánto duró, qué servicio cayó, cada consulta que
  se hizo mientras tanto, qué hizo la cola de facturas en espera y cuánto se vendió durante el corte.
- Los cortes se ven en una lista con filtros (menú *Cortes*, solo administradores) y, además, en un archivo aparte por
  base y por mes junto al log de Odoo (`bl_afip_cortes-<base>-AAAA-MM.log`), que se guarda 3 meses.
- Una ARCA lenta que sigue facturando no cuenta como corte: enciende **ARCA ALERTA** y queda registrada aparte.
- Lo que se considera lento se recalcula solo: un 15 % más que lo normal de los últimos 30 días, con un piso de 1 s.
  Lo que tarda ARCA todos los días no se toma como lentitud.

### Ningún CAE se pierde

- Cada pedido de CAE queda en **custodia** antes de escribirse en la factura. Si la operación de Odoo se revierte después
  de que ARCA autorizó (por ejemplo, por un choque entre transacciones), el CAE no se pierde: la venta lo adopta al
  reintentar y no se pide un número nuevo.
- Ante una respuesta dudosa, primero se pregunta a ARCA si el comprobante ya existe y recién después se reintenta.
- **Comprobantes faltantes**: asistente que compara lo autorizado en ARCA con lo que tiene Odoo y muestra el detalle.

### Punto de venta (bl_afip_status_pos)

- Pastilla compacta en la barra de la caja con el mismo estado que el sistema.
- Aviso al tocar *Pago* con ARCA caído, antes de llegar a la pantalla de cobro.
- Con ARCA caído, la caja puede **frenar** el cobro o **cobrar y dejar la factura en espera**.
- Las facturas en espera salen solas cuando ARCA vuelve, en tandas configurables, con la fecha del cobro o, si ARCA ya
  no la acepta, con la del día.
- Aviso al abrir una caja con el diario de facturación mal configurado.

## Ajustes

En Ajustes, pestaña BlackLabs:

| Ajuste | Valor de fábrica |
|---|---|
| Frenar *Validar* cuando ARCA esté caído | sí |
| Espera máxima de una respuesta de ARCA | 8 s |
| Con ARCA operativo, consultar cada | 5 min |
| Con ARCA caído, volver a probar cada | 60 s |
| Lento desde: empieza en (después se ajusta solo con los tiempos de los últimos 30 días) | 5 s |
| Consultar a ARCA al crear una orden de venta (con el puente de Ventas) | sí |
| Qué hace la caja con ARCA caído | frenar |
| Avisar al tocar *Pago* con ARCA caído | sí |
| Las facturas en espera salen solas cuando ARCA vuelve | sí |
| Modo de prueba (habilitar, modo soft o firewall, minutos) | apagado |

Desde la 18.0.1.2.0 ya no existe el ajuste «Verificar ARCA antes de pedir CAE»: esa consulta aparte al facturar era la
que podía chocar con el pedido del CAE.

## Modos de prueba de caída de ARCA

- **soft** (por defecto): simula HTTP 503 sin tocar la red.
- **firewall**: bloquea la salida HTTPS hacia ARCA/AFIP con un script del sistema.

Guardas: solo un administrador del sistema puede activarlo, tiene que estar habilitado en Ajustes, todo bloqueo vence
solo, los incidentes de prueba quedan marcados y, si falta el script del modo firewall, se rechaza sin caer a soft en
silencio.

## Instalacion manual obligatoria para modo firewall (root)

Los archivos versionados en el modulo son:

- bl_afip_status/scripts/bl_afip_firewall_block.sh
- bl_afip_status/scripts/sudoers-bl-afip-firewall

Instalacion (una sola vez por servidor):

1. Copiar script:
	cp /opt/odoo18/sources/BlackLabs/bl_afip_status/bl_afip_status/scripts/bl_afip_firewall_block.sh /usr/local/bin/bl_afip_firewall_block.sh
2. Asegurar owner del script:
	chown root:root /usr/local/bin/bl_afip_firewall_block.sh
3. Asegurar permisos del script:
	chmod 755 /usr/local/bin/bl_afip_firewall_block.sh
4. Copiar sudoers:
	cp /opt/odoo18/sources/BlackLabs/bl_afip_status/bl_afip_status/scripts/sudoers-bl-afip-firewall /etc/sudoers.d/bl-afip-firewall
5. Asegurar owner de sudoers:
	chown root:root /etc/sudoers.d/bl-afip-firewall
6. Asegurar permisos de sudoers:
	chmod 440 /etc/sudoers.d/bl-afip-firewall
7. Validar sintaxis sudoers (obligatorio):
	visudo -c
8. Verificar ejecucion sin password desde usuario de servicio:
	sudo -u odoo18 -H sudo -n /usr/local/bin/bl_afip_firewall_block.sh unblock

### Advertencia de seguridad (critica)

El sudoers permite que odoo18 ejecute ese script como root sin password.

Por eso los pasos de owner/permisos no son cosmeticos:

- Si el script quedara escribible por odoo18, ese usuario podria escalar a root modificando su contenido.
- Si sudoers no queda root:root 440, se abre riesgo de manipulacion o de ruptura de sudo.

## Instalación y actualización

1. Detener el servicio de Odoo.
2. Actualizar con `--stop-after-init` los módulos involucrados (`-u bl_afip_status`; en una base con Punto de venta,
   `-i bl_afip_status_pos` la primera vez).
3. Iniciar el servicio.

No usar recarga en caliente para cambios de Python u OWL: puede dejar desfasados el servidor y la interfaz. Las cajas
abiertas tienen que recargarse para tomar la pastilla nueva.
