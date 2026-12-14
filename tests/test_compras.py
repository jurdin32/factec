"""Pruebas de proveedores y facturas de compra del paquete."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError


@pytest.fixture
def compras(entorno_django):
    from factec.django import compras as mod

    def vaciar() -> None:
        mod.FacturaCompra.objects.all().delete()
        mod.Proveedor.objects.all().delete()

    vaciar()
    yield mod
    vaciar()


def _proveedor(compras, **cambios):
    datos = {
        "razon_social": "DISTRIBUIDORA ANDINA CÍA. LTDA.",
        "identificacion": "1790012345001",
        "tipo_identificacion": "04",
        "contacto": "Ana Pérez",
    }
    datos.update(cambios)
    return compras.Proveedor.objects.create(**datos)


def _factura(compras, proveedor=None, **cambios):
    proveedor = proveedor or _proveedor(compras)
    datos = {
        "proveedor": proveedor,
        "numero": "001001000000123",
        "fecha": date(2026, 12, 1),
        "concepto": "Compra de mercadería",
    }
    datos.update(cambios)
    return compras.FacturaCompra.objects.create(**datos)


def test_el_proveedor_es_un_cliente_y_no_se_repite(compras):
    from factec.django.documentos import Cliente

    proveedor = _proveedor(compras)
    assert isinstance(proveedor, Cliente)
    assert proveedor.contacto == "Ana Pérez"
    assert proveedor.activo is True

    repetido = compras.Proveedor(
        razon_social="OTRO",
        identificacion="1790012345001",
        tipo_identificacion="04",
    )
    with pytest.raises(ValidationError) as error:
        repetido.full_clean()
    assert "identificacion" in error.value.message_dict


def test_la_factura_compra_suma_bases_e_iva_de_sus_lineas(compras):
    factura = _factura(compras)
    factura.detalles.create(
        descripcion="Bien gravado", cantidad=Decimal("2"),
        precio_unitario=Decimal("10"), descuento=Decimal("1"),
        codigo_porcentaje_iva="4",
    )
    factura.detalles.create(
        descripcion="Exento", cantidad=Decimal("1"),
        precio_unitario=Decimal("5"), codigo_porcentaje_iva="7",
    )
    factura.detalles.create(
        descripcion="No objeto", cantidad=Decimal("1"),
        precio_unitario=Decimal("4"), codigo_porcentaje_iva="6",
    )
    factura.detalles.create(
        descripcion="Cero", cantidad=Decimal("1"),
        precio_unitario=Decimal("3"), codigo_porcentaje_iva="0",
    )

    totales = factura.recalcular_totales()

    assert totales["base_iva"] == Decimal("19.00")
    assert totales["valor_iva"] == Decimal("2.85")
    assert totales["base_exenta"] == Decimal("5.00")
    assert totales["base_no_grava"] == Decimal("4.00")
    assert totales["base_iva_0"] == Decimal("3.00")
    assert totales["total"] == Decimal("33.85")

    factura.refresh_from_db()
    assert factura.total == Decimal("33.85")
    assert factura.numero_con_guiones == "001-001-000000123"
    assert factura.detalles.first().total == Decimal("21.85")


def test_la_linea_hereda_del_producto_y_la_factura_normaliza_el_numero(compras):
    from factec.django.documentos import Producto

    producto = Producto.objects.create(
        codigo_principal="CAJA-1", descripcion="CAJA DE DOCE",
        unidad_medida="CAJA", precio_costo=Decimal("8.50"),
        codigo_porcentaje_iva="4",
    )
    factura = _factura(compras, numero="001-001-000000124")
    linea = factura.detalles.create(producto=producto, cantidad=Decimal("2"))

    assert factura.numero == "001001000000124"
    assert linea.descripcion == "CAJA DE DOCE"
    assert linea.codigo_principal == "CAJA-1"
    assert linea.unidad_medida == "CAJA"
    assert linea.precio_unitario == Decimal("8.50")
    assert linea.codigo_porcentaje_iva == "4"
    assert linea.precio_total_sin_impuesto == Decimal("17.00")
    assert linea.valor_iva == Decimal("2.55")


def test_sincronizar_la_compra_sin_inventario_ni_contabilidad_no_falla(compras):
    factura = _factura(compras)
    factura.detalles.create(
        descripcion="Bien", cantidad=Decimal("1"),
        precio_unitario=Decimal("10"), codigo_porcentaje_iva="4",
    )

    resultado = compras.sincronizar_factura_compra(factura)

    assert resultado["movimientos"] == []
    assert resultado["contabilidad"]["compra"] is None
    assert factura.contabilizada is False
    factura.refresh_from_db()
    assert factura.total == Decimal("11.50")
    # Es idempotente: repetirla no cambia nada.
    compras.sincronizar_factura_compra(factura)
    assert factura.detalles.count() == 1
