/** @odoo-module **/
/* Copyright 2026 Ernesto Bernis - BlackLabs */

import { Component, onMounted, useRef } from "@odoo/owl";
import { Dialog } from "@web/core/dialog/dialog";

/** Después de cobrar una venta cuya factura quedó en espera. */
export class BlAfipPendingDialog extends Component {
    static template = "bl_afip_status_pos.PendingDialog";
    static components = { Dialog };
    static props = {
        amount: String,
        refund: { type: Boolean, optional: true },
        pending: Number,
        close: Function,
    };

    setup() {
        this.okRef = useRef("ok");
        onMounted(() => this.okRef.el?.focus());
    }

    accept() {
        this.props.close();
    }
}
