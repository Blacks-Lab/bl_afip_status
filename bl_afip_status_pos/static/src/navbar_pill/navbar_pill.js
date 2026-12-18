/** @odoo-module **/
/* Copyright 2026 Ernesto Bernis - BlackLabs */

import { Component } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { usePopover } from "@web/core/popover/popover_hook";
import { usePos } from "@point_of_sale/app/store/pos_hook";
import { Navbar } from "@point_of_sale/app/navbar/navbar";
import {
    BL_AFIP_LEVELS,
    blAfipEvery,
    blAfipHour,
    blAfipIsPast,
    blAfipMinutesAgo,
    blAfipSeconds,
} from "../bl_afip_format";

function levelInfo(level) {
    return BL_AFIP_LEVELS[level] || BL_AFIP_LEVELS.loading;
}

/** Detalle que abre la pastilla: lee el estado vivo de la caja, así se actualiza abierto. */
export class BlAfipPosDetail extends Component {
    static template = "bl_afip_status_pos.PillDetail";
    static props = { close: { type: Function, optional: true } };

    setup() {
        this.pos = usePos();
    }

    get level() {
        return this.pos.blAfipLevel;
    }

    get service() {
        return this.pos.blAfipService || {};
    }

    get pillLabel() {
        return levelInfo(this.level).pill;
    }

    get estado() {
        // Con error, el servidor dice de qué: «Falla de configuración» o «ARCA responde con error», igual que el escritorio y la cola.
        if (this.level === "error" && this.service.state_label) {
            return this.service.state_label;
        }
        return levelInfo(this.level).estado;
    }

    get message() {
        const text = levelInfo(this.level).message;
        if (this.level === "warning") {
            // El umbral se recalcula cada día: se muestra con un decimal y coma, «más de 1,0 s».
            const threshold = Number(this.pos.blAfip.payload.slow_threshold) || 5;
            return text.toString().replace("%s", threshold.toFixed(1).replace(".", ","));
        }
        return text;
    }

    get reason() {
        return ["down", "error"].includes(this.level) ? this.service.message || "" : "";
    }

    get timeLabel() {
        switch (this.level) {
            case "down":
                return _t("Caído desde");
            case "error":
                return _t("Desde");
            case "nodata":
            case "loading":
                return _t("Último dato");
            default:
                return _t("Última comprobación");
        }
    }

    get timeValue() {
        const service = this.service;
        switch (this.level) {
            case "nodata":
                return _t("no disponible");
            case "loading":
                return _t("todavía ninguno");
            case "down":
                return blAfipHour(service.down_since || service.last_check);
            case "error":
                return blAfipHour(service.last_check);
            case "warning":
                return _t("%(hour)s (tardó %(seconds)s s)", {
                    hour: blAfipHour(service.last_check),
                    seconds: blAfipSeconds(service.response_time),
                });
            default: {
                const minutes = blAfipMinutesAgo(service.last_check);
                const ago = minutes ? _t("hace %s min", minutes) : _t("hace menos de 1 min");
                return `${blAfipHour(service.last_check)} (${ago})`;
            }
        }
    }

    get nextValue() {
        if (this.level === "nodata") {
            return _t("al reconectar");
        }
        const service = this.service;
        if (this.level === "loading" || !service.next_check_at || blAfipIsPast(service.next_check_at)) {
            return _t("en unos segundos");
        }
        return `${blAfipHour(service.next_check_at)} (${blAfipEvery(service.interval_seconds)})`;
    }

    get footer() {
        const info = this.pos.blAfip;
        return info.posNumber ? _t("%(caja)s · Punto de venta ARCA %(numero)s", {
            caja: info.configName,
            numero: info.posNumber,
        }) : info.configName;
    }

    probeNow() {
        this.pos.blAfipProbeNow();
    }
}

export class BlAfipPosPill extends Component {
    static template = "bl_afip_status_pos.NavbarPill";
    static props = {};

    setup() {
        this.pos = usePos();
        this.popover = usePopover(BlAfipPosDetail, {
            position: "bottom-start",
            popoverClass: "bl-afip-pos-popover",
            arrow: false,
        });
    }

    get level() {
        return this.pos.blAfipLevel;
    }

    get label() {
        return levelInfo(this.level).pill;
    }

    get payload() {
        return (this.pos.blAfip && this.pos.blAfip.payload) || {};
    }

    // Contador de facturas en espera, debajo de la pastilla.
    get queue() {
        return (this.pos.blAfip && this.pos.blAfip.queue) || {};
    }

    get queueTotal() {
        const queue = this.queue;
        return (queue.done || 0) + (queue.waiting || 0) + (queue.processing || 0);
    }

    get queueRunning() {
        return Boolean(this.queue.running) && this.queueTotal > 0;
    }

    get showQueue() {
        return this.pos.blAfipQueuePending > 0 || this.queueRunning;
    }

    get queueLabel() {
        if (this.queueRunning) {
            return _t("Saliendo: %(done)s de %(total)s", { done: this.queue.done || 0, total: this.queueTotal });
        }
        return _t("Pendientes ARCA: %(count)s", { count: this.pos.blAfipQueuePending });
    }

    get queueProgress() {
        return this.queueTotal ? Math.round((100 * (this.queue.done || 0)) / this.queueTotal) : 0;
    }

    get showTestButton() {
        return Boolean(this.pos.blAfip && this.pos.blAfip.hasData && this.payload.test_mode_enabled && this.payload.can_test);
    }

    get testButtonLabel() {
        const active = Boolean(this.payload.test_block_active);
        if ((this.payload.test_block_mode || "soft") === "firewall") {
            return active ? _t("FW BLOQ") : _t("FW REAL");
        }
        return active ? _t("ARCA BLOQ") : _t("ARCA REAL");
    }

    toggleDetail(ev) {
        if (this.popover.isOpen) {
            this.popover.close();
        } else {
            this.popover.open(ev.currentTarget, {});
        }
    }

    toggleTest() {
        this.pos.blAfipToggleTest();
    }
}

Navbar.components = { ...Navbar.components, BlAfipPosPill };
