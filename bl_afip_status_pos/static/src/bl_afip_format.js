/** @odoo-module **/
/* Copyright 2026 Ernesto Bernis - BlackLabs */

import { deserializeDateTime } from "@web/core/l10n/dates";
import { _t } from "@web/core/l10n/translation";

const { DateTime } = luxon;

// Textos de la pastilla y del detalle, uno por estado.
export const BL_AFIP_LEVELS = {
    ok: {
        pill: _t("ARCA OK"),
        estado: _t("Operativo"),
        message: _t("Se puede facturar normalmente."),
    },
    down: {
        pill: _t("ARCA CAÍDO"),
        estado: _t("No responde"),
        message: _t(
            "No se puede facturar mientras ARCA no responda. Cuando vuelva, esta pastilla se pone verde sola."
        ),
    },
    error: {
        pill: _t("ARCA REVISAR"),
        estado: _t("ARCA responde con error"),
        message: _t(
            "El certificado o los datos de ARCA no son válidos. Avisale al administrador: se corrige en Ajustes → Módulos BlackLabs → Estado ARCA."
        ),
    },
    nodata: {
        pill: _t("ARCA SIN DATOS"),
        estado: _t("Sin datos"),
        message: _t(
            "La caja no puede leer el estado (sin conexión con el servidor). No se muestra un estado viejo como si fuera actual."
        ),
    },
    warning: {
        pill: _t("ARCA ALERTA"),
        estado: _t("Responde, pero lento"),
        message: _t("Se puede facturar, pero ARCA está tardando más de %s s: cada factura puede demorar."),
    },
    loading: {
        pill: _t("ARCA CHECK"),
        estado: _t("Verificando"),
        message: _t("Se está consultando a ARCA por primera vez; en segundos queda en verde o en rojo."),
    },
};

export const BL_AFIP_SEVERITY = { ok: 0, loading: 1, warning: 2, error: 3, down: 4 };

function toDateTime(value) {
    if (!value) {
        return null;
    }
    const dt = deserializeDateTime(value);
    return dt.isValid ? dt : null;
}

export function blAfipHour(value) {
    const dt = toDateTime(value);
    return dt ? dt.toFormat("HH:mm") : "";
}

export function blAfipMinutesAgo(value) {
    const dt = toDateTime(value);
    return dt ? Math.max(0, Math.floor(DateTime.now().diff(dt, "minutes").minutes)) : null;
}

export function blAfipIsPast(value) {
    const dt = toDateTime(value);
    return Boolean(dt) && dt <= DateTime.now();
}

export function blAfipEvery(seconds) {
    const value = Number(seconds) || 0;
    if (value === 60) {
        return _t("cada minuto");
    }
    if (value > 0 && value % 60 === 0) {
        return _t("cada %s min", value / 60);
    }
    return value > 0 ? _t("cada %s s", value) : "";
}

export function blAfipSeconds(value) {
    return (Number(value) || 0).toFixed(1).replace(".", ",");
}
