"""Admin de los proveedores y de las facturas de compra."""

from __future__ import annotations

from typing import Any

from django.contrib import admin, messages
from django.core.exceptions import ValidationError

from . import compras
from .admin_filtros import AdminConAjustes, filtro_por_fecha
from .admin_registro import registrar

__all__ = [
    "ProveedorAdmin",
    "FacturaCompraAdmin",
    "FacturaCompraDetalleAdmin",
    "FacturaCompraDetalleInline",
]


@registrar(compras.Proveedor)
class ProveedorAdmin(AdminConAjustes):
    """Registro de proveedores, con su contacto y su estado."""

    list_display = (
        "razon_social", "identificacion", "contacto", "telefono", "email",
        "activo", "compras_registradas",
    )
    list_filter = (
        "activo", "tipo_identificacion",
        filtro_por_fecha("creado", "Alta"),
    )
    search_fields = (
        "razon_social", "identificacion", "contacto", "email", "telefono",
    )
    ordering = ("razon_social",)
    list_per_page = 50

    def get_queryset(self, request: Any) -> Any:
        from django.db.models import Count

        return super().get_queryset(request).annotate(
            _compras=Count("facturas_compra", distinct=True)
        )

    @admin.display(description="Compras", ordering="_compras")
    def compras_registradas(self, obj: Any) -> int:
        return getattr(obj, "_compras", 0) or 0


class FacturaCompraDetalleInline(admin.TabularInline):
    """Las líneas de la factura del proveedor."""

    model = compras.FacturaCompraDetalle
    extra = 0
    fields = (
        "producto", "descripcion", "cantidad", "precio_unitario", "descuento",
        "codigo_porcentaje_iva", "ingresa_inventario",
    )
    autocomplete_fields = ("producto",)


@registrar(compras.FacturaCompra)
class FacturaCompraAdmin(AdminConAjustes):
    """Facturas de compra: al guardar se integran con inventario y contabilidad."""

    list_display = (
        "proveedor", "tipo_comprobante", "numero_con_guiones", "fecha",
        "total", "contabilizada",
    )
    list_filter = (
        "tipo_comprobante", "contabilizada", "cod_sustento",
        filtro_por_fecha("fecha", "Fecha"),
    )
    search_fields = (
        "numero", "autorizacion", "concepto", "proveedor__razon_social",
        "proveedor__identificacion",
    )
    date_hierarchy = "fecha"
    inlines = (FacturaCompraDetalleInline,)
    list_per_page = 50
    ordering = ("-fecha", "-pk")
    readonly_fields = (
        "base_no_grava", "base_exenta", "base_iva_0", "base_iva", "valor_iva",
        "total", "contabilizada",
    )
    fieldsets = (
        (
            "Comprobante del proveedor",
            {
                "fields": (
                    "proveedor", "tipo_comprobante", "numero", "autorizacion",
                    "fecha", "concepto", "cod_sustento", "forma_pago",
                )
            },
        ),
        (
            "Totales",
            {
                "fields": (
                    "propina", "base_no_grava", "base_exenta", "base_iva_0",
                    "base_iva", "valor_iva", "total", "contabilizada",
                )
            },
        ),
    )

    def save_related(self, request: Any, form: Any, formsets: Any, change: bool) -> None:
        super().save_related(request, form, formsets, change)
        try:
            resultado = compras.sincronizar_factura_compra(
                form.instance, usuario=request.user, contabilizar=True
            )
        except ValidationError as error:
            for texto in error.messages:
                self.message_user(request, texto, level=messages.ERROR)
            return
        avisos = resultado.get("contabilidad", {}).get("avisos") or []
        for aviso in avisos:
            self.message_user(request, aviso, level=messages.WARNING)


@registrar(compras.FacturaCompraDetalle)
class FacturaCompraDetalleAdmin(AdminConAjustes):
    """Las líneas de las facturas de compra, por si hay que buscarlas sueltas."""

    list_display = (
        "factura", "descripcion", "cantidad", "precio_unitario",
        "codigo_porcentaje_iva", "ingresa_inventario",
    )
    list_filter = ("codigo_porcentaje_iva", "ingresa_inventario")
    search_fields = (
        "descripcion", "codigo_principal", "factura__numero",
        "factura__proveedor__razon_social",
    )
    list_select_related = ("factura", "factura__proveedor")
    list_per_page = 50
    ordering = ("-factura__fecha", "factura", "pk")
