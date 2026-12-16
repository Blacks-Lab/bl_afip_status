{
    "name": "BlackLabs - Estado de servicio ARCA",
    "summary": "Monitoreo de ARCA con degradación controlada para la facturación electrónica",
    "description": "Indicador de estado de servicio de ARCA para la facturación electrónica. Requiere l10n_ar_afipws_fe (adhoc) y se instala con stop/upgrade/start para asegurar que los assets y la carga de Python queden consistentes.",
    "version": "18.0.1.2.0",
    "author": "Ernesto Bernis - BlackLabs",
    "website": "https://github.com/Blacks-Lab",
    "license": "LGPL-3",
    "category": "Accounting/Localizations/EDI",
    # El ítem «BlackLabs» de Ajustes no lo crea ningún módulo aparte: lo asegura hooks.py al instalar
    # (pre_init_hook) y al actualizar (migrations/), y la sección de este módulo cuelga de él.
    "depends": ["l10n_ar_afipws_fe", "base_setup", "bus", "web"],
    "data": [
        "security/bl_afip_status_security.xml",
        "security/ir.model.access.csv",
        "data/ir_cron_data.xml",
        "wizards/bl_afip_missing_wizard_views.xml",
        "views/bl_afip_status_views.xml",
        "views/bl_afip_cae_custody_views.xml",
        "views/res_config_settings_views.xml",
    ],
    "assets": {
        "web.assets_backend": [
            "bl_afip_status/static/src/systray/bl_afip_systray.scss",
            "bl_afip_status/static/src/systray/bl_afip_systray.js",
            "bl_afip_status/static/src/systray/bl_afip_systray.xml",
            "bl_afip_status/static/src/scss/settings_card.scss",
            "bl_afip_status/static/src/scss/missing_wizard.scss",
        ],
    },
    "pre_init_hook": "pre_init_hook",
    "post_init_hook": "post_init_hook",
    "installable": True,
    "application": False,
}
