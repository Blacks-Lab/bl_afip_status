/** @odoo-module **/
/* Copyright 2026 Ernesto Bernis - BlackLabs */
import { onWillStart, useState } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { listView } from "@web/views/list/list_view";
import { ListController } from "@web/views/list/list_controller";

/**
 * Lista de cortes con la banda del umbral arriba: desde cuántos segundos es lento hoy cada tipo de consulta.
 * Odoo 18 ya no dibuja `banner_route` (la vista lo declara, pero ninguna plantilla lo muestra): la banda va en la
 * plantilla de la lista.
 */
export class BlAfipCutListController extends ListController {
    static template = "bl_afip_status.CutListView";

    setup() {
        super.setup();
        this.orm = useService("orm");
        this.band = useState({ rows: [], computed: "", before: "", settings: "" });
        onWillStart(async () => {
            Object.assign(this.band, await this.orm.call("bl.afip.slow.threshold", "bl_band", []));
        });
    }
}

registry.category("views").add("bl_afip_cut_list", {
    ...listView,
    Controller: BlAfipCutListController,
});
