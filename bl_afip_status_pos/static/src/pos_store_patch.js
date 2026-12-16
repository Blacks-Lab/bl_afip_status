/** @odoo-module **/
/* Copyright 2026 Ernesto Bernis - BlackLabs */

import { patch } from "@web/core/utils/patch";
import { _t } from "@web/core/l10n/translation";
import { PosStore } from "@point_of_sale/app/store/pos_store";
import { makeAwaitable } from "@point_of_sale/app/store/make_awaitable_dialog";
import { BL_AFIP_SEVERITY } from "./bl_afip_format";
import { BlAfipDownDialog } from "./down_dialog/down_dialog";

// Mismo latido que la pastilla de la barra: cada pedido lee lo guardado y solo dispara la consulta
// compartida si venció su intervalo. Sin caja abierta no hay latido.
const POLL_OK_MS = 5 * 60 * 1000;
const POLL_ALERT_MS = 45 * 1000;

patch(PosStore.prototype, {
    async afterProcessServerData() {
        const result = await super.afterProcessServerData(...arguments);
        this.blAfipInit();
        return result;
    },

    blAfipInit() {
        const info = this.session?._bl_afip || {};
        const initial = info.state || {};
        this.blAfip = {
            companyId: info.company_id || false,
            afipWs: info.afip_ws || false,
            posNumber: info.pos_number || 0,
            configName: info.config_name || this.config?.name || "",
            payload: initial,
            hasData: Boolean(initial.visible),
            busy: false,
            queue: { waiting: 0, processing: 0, error: 0, running: false, done: 0 },
        };
        this._blAfipPoll = null;
        this._blAfipPollDelay = null;
        try {
            this.bus.addChannel("bl_afip_status");
            this.bus.subscribe("bl_afip_status/update", () => this.blAfipReload());
            this.bus.subscribe("bl_afip_status/queue", (payload) => this._blAfipQueueMessage(payload));
        } catch (error) {
            console.warn("bl_afip_status_pos: sin avisos del servidor, queda solo el latido", error);
        }
        this.blAfipReload();
        this.blAfipQueueReload();
        this.blAfipConfigCheck(info);
    },

    // Caja mal configurada: solo avisa, la caja se usa igual. El aviso del diario viene con los datos de la
    // caja; el del punto de venta se pregunta después de abrir, para no demorar la apertura.
    async blAfipConfigCheck(info) {
        if (info.warn_config === false) {
            return;
        }
        if (info.config_warning) {
            this._blAfipConfigNotify(info.config_warning);
            return;
        }
        if (!info.afip_ws || !this.session?.id) {
            return;
        }
        try {
            const text = await this.env.services.orm.silent.call("pos.session", "bl_afip_check_pos_number", [
                this.session.id,
            ]);
            if (text) {
                this._blAfipConfigNotify(text);
            }
        } catch {
            // Sin respuesta no hay aviso: la caja sigue igual.
        }
    },

    _blAfipConfigNotify(text) {
        this.notification.add(text, {
            title: _t("Caja mal configurada"),
            type: "warning",
            sticky: true,
            className: "bl-afip-pos-toast bl-afip-pos-toast-mal",
        });
    },

    get blAfipService() {
        const info = this.blAfip;
        if (!info) {
            return null;
        }
        const own = (info.payload.services || []).filter((service) => service.company_id === info.companyId);
        if (info.afipWs) {
            const match = own.find((service) => service.afip_ws_code === info.afipWs);
            if (match) {
                // WSAA da el permiso para usar WSFE: si está caído no se puede facturar aunque WSFE responda, y la
                // pastilla del sistema ya lo muestra. Se toma el peor de los dos; si empatan, el servicio del diario.
                // MEDIDO el 16/12 en el banco: con WSAA caído y WSFE operativo, la caja mostraba «ok».
                const wsaa = own.find((service) => service.afip_ws_code === "wsaa");
                if (wsaa && (BL_AFIP_SEVERITY[wsaa.level] || 0) > (BL_AFIP_SEVERITY[match.level] || 0)) {
                    return wsaa;
                }
                return match;
            }
        }
        let worst = null;
        for (const service of own) {
            if (!worst || (BL_AFIP_SEVERITY[service.level] || 0) > (BL_AFIP_SEVERITY[worst.level] || 0)) {
                worst = service;
            }
        }
        return worst;
    },

    get blAfipLevel() {
        const info = this.blAfip;
        if (!info || !info.hasData) {
            return "nodata";
        }
        const service = this.blAfipService;
        return (service && service.level) || info.payload.level || "loading";
    },

    _blAfipSchedule() {
        const delay = this.blAfipLevel === "ok" ? POLL_OK_MS : POLL_ALERT_MS;
        if (this._blAfipPoll && this._blAfipPollDelay === delay) {
            return;
        }
        if (this._blAfipPoll) {
            clearInterval(this._blAfipPoll);
        }
        this._blAfipPollDelay = delay;
        this._blAfipPoll = setInterval(() => this.blAfipReload(), delay);
    },

    _blAfipApply(data) {
        if (data && data.visible) {
            this.blAfip.payload = data;
            this.blAfip.hasData = true;
        } else {
            this.blAfip.hasData = false;
        }
    },

    async blAfipReload() {
        try {
            const data = await this.env.services.orm.silent.call("bl.afip.status", "get_systray_state", []);
            this._blAfipApply(data);
            // Con facturas en espera, el latido también repone el conteo si se perdió un aviso de la cola.
            if (this.blAfipQueuePending) {
                await this.blAfipQueueReload();
            }
        } catch {
            // Sin servidor no se muestra un estado viejo como si fuera actual.
            this.blAfip.hasData = false;
        } finally {
            this._blAfipSchedule();
        }
    },

    async blAfipProbeNow() {
        this.blAfip.busy = true;
        try {
            const data = await this.env.services.orm.silent.call("bl.afip.status", "probe_now", []);
            this._blAfipApply(data);
            const ok = this.blAfipLevel === "ok";
            this.notification.add(
                ok ? _t("ARCA responde correctamente.") : _t("ARCA sigue sin responder correctamente."),
                { type: ok ? "success" : "warning" }
            );
        } catch {
            this.blAfip.hasData = false;
        } finally {
            this.blAfip.busy = false;
            this._blAfipSchedule();
        }
    },

    async blAfipToggleTest() {
        this.blAfip.busy = true;
        try {
            const target = !this.blAfip.payload.test_block_active;
            const data = await this.env.services.orm.call("bl.afip.status", "bl_toggle_test_block", [], {
                blocked: target,
            });
            this._blAfipApply(data);
            const active = Boolean(this.blAfip.payload.test_block_active);
            this.notification.add(
                active ? _t("Simulación de caída ARCA activada.") : _t("Simulación de caída ARCA desactivada."),
                { type: active ? "warning" : "success" }
            );
        } catch (error) {
            // El servidor dice por qué (por ejemplo, falta el script del modo Firewall): se muestra.
            const reason = error?.data?.message;
            this.notification.add(reason || _t("No se pudo cambiar el modo de prueba de ARCA."), { type: "danger" });
        } finally {
            this.blAfip.busy = false;
            this._blAfipSchedule();
        }
    },

    async pay() {
        if (await this.blAfipConfirmPay()) {
            return super.pay(...arguments);
        }
    },

    /** Con ARCA caído, el aviso va antes de la pantalla de pago. Usa el estado guardado. */
    async blAfipConfirmPay() {
        const info = this.blAfip;
        const order = this.get_order();
        if (order) {
            // Se vuelve a decidir cada vez que se toca Pago: si ARCA volvió, la venta sale con su factura ahora.
            order.bl_invoice_later = false;
        }
        if (!info || !info.afipWs || !order || !order.canPay() || this.blAfipLevel !== "down") {
            return true;
        }
        // Opción 8 de Ajustes apagada: sin aviso; con ARCA caído frena Validar o la factura queda en espera igual.
        if (info.payload.pos_warn_on_pay === false) {
            return true;
        }
        const queueMode = (info.payload.pos_down_mode || "block") === "queue";
        if (queueMode) {
            await this.blAfipQueueReload();
        }
        const choice = await makeAwaitable(this.dialog, BlAfipDownDialog, {
            service: this.blAfipService || {},
            mode: queueMode ? "queue" : "block",
            pending: this.blAfipQueuePending,
        });
        if (choice === "later") {
            // La marca viaja con la venta: el servidor la cobra y deja la factura en espera.
            order.bl_invoice_later = true;
            return true;
        }
        return choice === "continue";
    },

    // ------------------------------------------------------------------ facturas en espera de esta caja
    get blAfipQueuePending() {
        const queue = this.blAfip?.queue;
        return queue ? queue.waiting + queue.processing + queue.error : 0;
    },

    /** `finished` viene solo en los avisos de la tarea: true al terminar, false mientras salen. */
    _blAfipQueueApply(data, finished) {
        const queue = this.blAfip.queue;
        queue.waiting = data.waiting || 0;
        queue.processing = data.processing || 0;
        queue.error = data.error || 0;
        if (finished === undefined) {
            queue.running = Boolean(data.running);
        } else {
            queue.running = !finished;
            queue.done = data.done || 0;
        }
    },

    async blAfipQueueReload() {
        if (!this.blAfip?.afipWs || !this.config?.id) {
            return;
        }
        try {
            const data = await this.env.services.orm.silent.call("pos.order", "bl_pos_queue_state", [this.config.id]);
            this._blAfipQueueApply(data);
        } catch {
            // Sin servidor queda el último conteo: lo corrige el próximo aviso o el latido.
        }
    },

    _blAfipQueueMessage(payload) {
        if (!this.blAfip || !payload || payload.config_id !== this.config?.id) {
            return;
        }
        this._blAfipQueueApply(payload, Boolean(payload.finished));
        if (payload.finished && payload.done > 0 && !this.blAfipQueuePending) {
            this.notification.add(
                _t("Las %(count)s facturas en espera ya salieron con su CAE. No quedan pendientes.", {
                    count: payload.done,
                }),
                { title: _t("Facturas en espera"), type: "success", className: "bl-afip-pos-toast" }
            );
        }
    },
});
