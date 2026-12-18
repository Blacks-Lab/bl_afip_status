{
    "name": "BlackLabs - Estado ARCA para Punto de venta",
    "summary": "Estado de ARCA, aviso antes de cobrar y facturas en espera en el Punto de venta",
    "description": "Complemento del Estado de servicio ARCA para el Punto de venta. Se instala solo cuando "
    "el Punto de venta está instalado; si el Punto de venta se instala después, se habilita automáticamente.",
    "version": "18.0.1.2.0",
    "author": "Ernesto Bernis - BlackLabs",
    "website": "https://github.com/Blacks-Lab",
    "license": "LGPL-3",
    "category": "Accounting/Localizations/EDI",
    "depends": ["bl_afip_status", "point_of_sale"],
    "data": [
        "data/ir_cron_data.xml",
        "views/pos_order_views.xml",
        "views/res_config_settings_views.xml",
    ],
    "assets": {
        "point_of_sale._assets_pos": [
            "bl_afip_status_pos/static/src/**/*",
        ],
    },
    "auto_install": True,
    "installable": True,
    "application": False,
}
