/** @odoo-module **/
/* Copyright 2026 Ernesto Bernis - BlackLabs */

import { patch } from "@web/core/utils/patch";
import { PaymentScreen } from "@point_of_sale/app/screens/payment_screen/payment_screen";
import { BlAfipPendingDialog } from "./pending_dialog/pending_dialog";

// Una venta cuya factura quedó en espera no tiene factura que bajar ni ticket con CAE que imprimir: se avisa y se vuelve
// a productos.
patch(PaymentScreen.prototype, {
    shouldDownloadInvoice() {
        if (this.currentOrder?.bl_invoice_pending) {
            return false;
        }
        return super.shouldDownloadInvoice(...arguments);
    },

    get autoPrint() {
        return this._blAfipSkipReceipt ? false : super.autoPrint;
    },

    get nextScreen() {
        return this._blAfipSkipReceipt ? "ProductScreen" : super.nextScreen;
    },

    async afterOrderValidation() {
        const order = this.currentOrder;
        if (!order?.bl_invoice_pending) {
            return super.afterOrderValidation(...arguments);
        }
        // Una devolución es una nota de crédito: se dice así y el importe va sin signo. Visto en el navegador el 16/12,
        // con un cambio de producto: decía «La factura de $ -6.000,00».
        const total = order.get_total_with_tax();
        const refund = total < 0;
        const amount = this.env.utils.formatCurrency(Math.abs(total));
        this._blAfipSkipReceipt = true;
        let result;
        try {
            result = await super.afterOrderValidation(...arguments);
        } finally {
            this._blAfipSkipReceipt = false;
        }
        // Si otro módulo ya pasó a otra venta (cambio de producto, mesas), no se toca.
        if (this.pos.get_order() === order) {
            order.set_screen_data({ name: "" });
            this.pos.selectNextOrder();
            this.pos.showScreen("ProductScreen");
        }
        // El aviso no se espera: otro módulo puede tapar la pantalla con su barra hasta que termina la validación, y un
        // aviso esperado acá queda debajo y deja la caja trabada. Así aparece sobre productos apenas se cierra la barra.
        await this.pos.blAfipQueueReload();
        this.dialog.add(BlAfipPendingDialog, { amount, refund, pending: this.pos.blAfipQueuePending });
        return result;
    },
});
