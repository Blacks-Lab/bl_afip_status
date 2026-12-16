/** @odoo-module **/
/* Copyright 2026 Ernesto Bernis - BlackLabs */

import { Component, onMounted, useRef } from "@odoo/owl";
import { Dialog } from "@web/core/dialog/dialog";
import { blAfipHour, blAfipIsPast } from "../bl_afip_format";

export class BlAfipDownDialog extends Component {
    static template = "bl_afip_status_pos.DownDialog";
    static components = { Dialog };
    static props = {
        service: Object,
        // «block»: la caja frena al cobrar (de fábrica). «queue»: cobra y la factura queda en espera.
        mode: { type: String, optional: true },
        pending: { type: Number, optional: true },
        getPayload: Function,
        close: Function,
    };
    static defaultProps = { mode: "block", pending: 0 };

    setup() {
        this.backRef = useRef("back");
        // «Volver» queda marcada: Enter no entra al pago por descuido.
        onMounted(() => this.backRef.el?.focus());
    }

    get queueMode() {
        return this.props.mode === "queue";
    }

    get downSince() {
        return blAfipHour(this.props.service.down_since || this.props.service.last_check);
    }

    get lastCheck() {
        return blAfipHour(this.props.service.last_check);
    }

    get nextCheck() {
        const next = this.props.service.next_check_at;
        return !next || blAfipIsPast(next) ? "" : blAfipHour(next);
    }

    choose(choice) {
        this.props.getPayload(choice);
        this.props.close();
    }
}
