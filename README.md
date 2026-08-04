# bl_afip_status

Módulo de monitoreo del estado de ARCA para facturación electrónica.

## Requisitos
- Dependencia: l10n_ar_afipws_fe (adhoc)

## Instalación replicable
1. Detener el servidor Odoo.
2. Actualizar el módulo con el comando canónico de Odoo.
3. Reiniciar el servidor para asegurar que assets y módulos Python se carguen correctamente.

No usar reload en caliente para cambios en Python: eso deja el módulo sin cargar los cambios recientes y puede hacer que el indicador quede mudo en la interfaz.# bl_afip_status

Repositorio BlackLabs para monitoreo de disponibilidad AFIP en Odoo 18.

Contiene dos módulos:

- bl_afip_status: módulo principal de estado/incidentes, fallback de lectura y systray.
- bl_afip_status_sale: puente opcional para sondeo reactivo en creación de orden de venta.
