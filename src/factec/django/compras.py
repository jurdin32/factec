"""Proveedores y facturas de compra del negocio.

La factura electrónica es lo que **usted** emite; la factura de compra es la que
**le emiten** sus proveedores. Aquí se registran las dos cosas que hacen falta
para que la compra no quede suelta:

* :class:`Proveedor` — un cliente del paquete con los datos de contacto y el
  estado de la relación comercial. Hereda de :class:`Cliente`, así que sirve
  igual para la retención, la liquidación de compra y la contabilidad.
* :class:`FacturaCompra` y :class:`FacturaCompraDetalle` — la cabecera y las
  líneas de la factura del proveedor, con los mismos totales que pide el SRI.

El paquete no obliga a que existan la contabilidad ni el inventario. Cuando esas
aplicaciones están instaladas, :func:`sincronizar_factura_compra` deja la compra
en el registro contable (``conta_ec.Compra``), la contabiliza si hay configuración
y mete en el inventario los bienes del catálogo. Todo se hace por importaciones
diferidas: si falta alguna de las dos aplicaciones, se omite en silencio.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Dict, List, Optional

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver

from ..catalogos import PORCENTAJE_IVA, TarifaIva
from ..modelos import cuantizar
from .documentos import (
    IVA_POR_OMISION,
    OPCIONES_FORMA_PAGO,
    OPCIONES_TARIFA_IVA,
    OPCIONES_TIPO_COMPROBANTE,
    PAGO_POR_OMISION,
    Cliente,
    Producto,
    TipoComprobante,
    _importe,
    _solo_digitos,
)

__all__ = [
    "FacturaCompra",
    "FacturaCompraDetalle",
    "Proveedor",
    "anular_factura_compra",
    "retirar_integracion_de_compra",
    "sincronizar_factura_compra",
]

CERO = Decimal("0.00")
_DIFERENCIA = Decimal("0.005")


class Proveedor(Cliente):
    """Proveedor de bienes o servicios.

    Es un :class:`Cliente` (misma identificación y datos del SRI) con lo que
    necesita la compra: quién atiende, si sigue activo y notas internas. Por ser
    hijo de ``Cliente``, la contabilidad y las retenciones lo aceptan sin
    conversiones.
    """

    contacto = models.CharField(
        "persona de contacto", max_length=120, blank=True,
        help_text="Con quién se habla para pedir o reclamar.",
    )
    activo = models.BooleanField(
        "activo", default=True,
        help_text="Los inactivos no se ofrecen al registrar una compra.",
    )
    notas = models.TextField(
        "notas", blank=True,
        help_text="Condiciones, plazos, datos bancarios o cualquier cosa útil.",
    )

    class Meta:
        verbose_name = "proveedor"
        verbose_name_plural = "proveedores"
        ordering = ["razon_social"]

    def clean(self) -> None:
        super().clean()
        if not self.identificacion:
            return
        repetido = (
            Proveedor.objects.filter(identificacion=self.identificacion)
            .exclude(pk=self.pk)
            .exists()
        )
        if repetido:
            raise ValidationError(
                {"identificacion": "Ya hay un proveedor con esa identificación."}
            )


class FacturaCompra(models.Model):
    """La factura (o liquidación) que le emitió un proveedor.

    Guarda los totales ya separados por base imponible para que el registro de
    compras, el ATS y el asiento contable salgan de un solo sitio. Al guardar las
    líneas, :meth:`recalcular_totales` los vuelve a sumar.
    """

    proveedor = models.ForeignKey(
        Proveedor, verbose_name="proveedor", on_delete=models.PROTECT,
        related_name="facturas_compra",
    )
    tipo_comprobante = models.CharField(
        "tipo de comprobante", max_length=3, choices=OPCIONES_TIPO_COMPROBANTE,
        default=TipoComprobante.FACTURA.value,
    )
    cod_sustento = models.CharField(
        "código de sustento", max_length=2, default="01",
        help_text=(
            "Tabla 5 del SRI. Con 01 el IVA va al crédito tributario; con 02, 03 o "
            "sin derecho a crédito, el IVA forma parte del costo o gasto."
        ),
    )
    numero = models.CharField(
        "número", max_length=15, help_text="15 dígitos, sin guiones.",
    )
    autorizacion = models.CharField(
        "autorización", max_length=49, blank=True,
        help_text="Clave de acceso o número de autorización del comprobante.",
    )
    fecha = models.DateField("fecha de emisión")
    concepto = models.CharField("concepto", max_length=300, blank=True)
    forma_pago = models.CharField(
        "forma de pago", max_length=2, choices=OPCIONES_FORMA_PAGO,
        default=PAGO_POR_OMISION,
    )
    propina = models.DecimalField(
        "propina", max_digits=14, decimal_places=2, default=CERO
    )
    base_no_grava = models.DecimalField(
        "base no gravada (no objeto)", max_digits=14, decimal_places=2, default=CERO
    )
    base_exenta = models.DecimalField(
        "base exenta de IVA", max_digits=14, decimal_places=2, default=CERO
    )
    base_iva_0 = models.DecimalField(
        "base IVA 0 %", max_digits=14, decimal_places=2, default=CERO
    )
    base_iva = models.DecimalField(
        "base IVA gravada", max_digits=14, decimal_places=2, default=CERO
    )
    valor_iva = models.DecimalField(
        "IVA", max_digits=14, decimal_places=2, default=CERO
    )
    total = models.DecimalField(
        "total", max_digits=14, decimal_places=2, default=CERO
    )
    contabilizada = models.BooleanField(
        "contabilizada", default=False,
        help_text="La pone el paquete cuando la compra ya tiene asiento contable.",
    )
    creado = models.DateTimeField("creada", auto_now_add=True)
    actualizado = models.DateTimeField("actualizada", auto_now=True)

    class Meta:
        verbose_name = "factura de compra"
        verbose_name_plural = "facturas de compra"
        ordering = ["-fecha", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["proveedor", "tipo_comprobante", "numero"],
                name="sri_fe_facturacompra_unica",
            )
        ]
        indexes = [models.Index(fields=["fecha"], name="sri_fe_compra_fecha")]

    def __str__(self) -> str:
        return f"{self.get_tipo_comprobante_display()} {self.numero} · {self.proveedor}"

    @property
    def numero_con_guiones(self) -> str:
        limpio = _solo_digitos(self.numero)
        if len(limpio) != 15:
            return limpio
        return f"{limpio[:3]}-{limpio[3:6]}-{limpio[6:]}"

    @property
    def subtotal(self) -> Decimal:
        return (
            self.base_no_grava + self.base_exenta + self.base_iva_0 + self.base_iva
        )

    def clean(self) -> None:
        super().clean()
        self.numero = _solo_digitos(self.numero)
        if not self.numero:
            raise ValidationError({"numero": "El número es obligatorio."})
        if len(self.numero) != 15:
            raise ValidationError(
                {"numero": "El número del comprobante debe tener 15 dígitos."}
            )
        if not self.proveedor_id:
            raise ValidationError({"proveedor": "Elija el proveedor."})
        for campo, etiqueta in (
            ("base_no_grava", "base no gravada"),
            ("base_exenta", "base exenta"),
            ("base_iva_0", "base IVA 0 %"),
            ("base_iva", "base IVA gravada"),
            ("valor_iva", "IVA"),
            ("propina", "propina"),
            ("total", "total"),
        ):
            if (getattr(self, campo) or CERO) < CERO:
                raise ValidationError({campo: f"La {etiqueta} no puede ser negativa."})

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.numero = _solo_digitos(self.numero)
        super().save(*args, **kwargs)

    def recalcular_totales(self, guardar: bool = True) -> Dict[str, Decimal]:
        """Suma las líneas y reparte las bases según el IVA de cada una."""
        no_grava = Decimal("0.00")
        exenta = Decimal("0.00")
        iva_cero = Decimal("0.00")
        iva_gravada = Decimal("0.00")
        valor_iva = Decimal("0.00")
        for linea in self.detalles.all():
            base = _importe(linea.precio_total_sin_impuesto)
            codigo = str(linea.codigo_porcentaje_iva or "")
            if codigo in (TarifaIva.NO_OBJETO.value, TarifaIva.EXENTO.value):
                if codigo == TarifaIva.NO_OBJETO.value:
                    no_grava += base
                else:
                    exenta += base
            elif linea.tarifa_iva <= CERO:
                iva_cero += base
            else:
                iva_gravada += base
                valor_iva += _importe(linea.valor_iva)
        propina = _importe(self.propina or CERO)
        total = _importe(
            no_grava + exenta + iva_cero + iva_gravada + valor_iva + propina
        )
        self.base_no_grava = _importe(no_grava)
        self.base_exenta = _importe(exenta)
        self.base_iva_0 = _importe(iva_cero)
        self.base_iva = _importe(iva_gravada)
        self.valor_iva = _importe(valor_iva)
        self.total = total
        if guardar and self.pk:
            self.save(
                update_fields=[
                    "base_no_grava",
                    "base_exenta",
                    "base_iva_0",
                    "base_iva",
                    "valor_iva",
                    "total",
                    "actualizado",
                ]
            )
        return {
            "base_no_grava": self.base_no_grava,
            "base_exenta": self.base_exenta,
            "base_iva_0": self.base_iva_0,
            "base_iva": self.base_iva,
            "valor_iva": self.valor_iva,
            "total": self.total,
        }


class FacturaCompraDetalle(models.Model):
    """Una línea de la factura del proveedor."""

    factura = models.ForeignKey(
        FacturaCompra, verbose_name="factura de compra", on_delete=models.CASCADE,
        related_name="detalles",
    )
    producto = models.ForeignKey(
        Producto, verbose_name="producto o servicio", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="compras_detalle",
        help_text="Opcional: si es un bien del catálogo, puede entrar al inventario.",
    )
    descripcion = models.CharField("descripción", max_length=300)
    codigo_principal = models.CharField(
        "código principal", max_length=25, blank=True
    )
    unidad_medida = models.CharField("unidad de medida", max_length=50, blank=True)
    cantidad = models.DecimalField(
        "cantidad", max_digits=18, decimal_places=6, default=1
    )
    precio_unitario = models.DecimalField(
        "costo unitario", max_digits=18, decimal_places=6, default=0,
        help_text="Valor de compra sin impuestos y sin descuento.",
    )
    descuento = models.DecimalField(
        "descuento", max_digits=14, decimal_places=2, default=0
    )
    codigo_porcentaje_iva = models.CharField(
        "IVA que aplica", max_length=2, choices=OPCIONES_TARIFA_IVA,
        default=IVA_POR_OMISION,
    )
    ingresa_inventario = models.BooleanField(
        "ingresa al inventario", default=True,
        help_text=(
            "Solo aplica a los productos (bienes) del catálogo. Los servicios y los "
            "textos libres no mueven existencias."
        ),
    )

    class Meta:
        verbose_name = "línea de factura de compra"
        verbose_name_plural = "líneas de factura de compra"
        ordering = ["pk"]

    def __str__(self) -> str:
        return f"{self.descripcion} × {self.cantidad}"

    @property
    def tarifa_iva(self) -> Decimal:
        return PORCENTAJE_IVA.get(str(self.codigo_porcentaje_iva), CERO)

    @property
    def precio_total_sin_impuesto(self) -> Decimal:
        base = (self.cantidad or CERO) * (self.precio_unitario or CERO)
        return _importe(base - (self.descuento or CERO))

    @property
    def valor_iva(self) -> Decimal:
        return cuantizar(self.precio_total_sin_impuesto * self.tarifa_iva / Decimal("100"))

    @property
    def total(self) -> Decimal:
        return _importe(self.precio_total_sin_impuesto + self.valor_iva)

    def clean(self) -> None:
        super().clean()
        if (self.cantidad or CERO) <= CERO:
            raise ValidationError({"cantidad": "La cantidad debe ser mayor que cero."})
        if (self.precio_unitario or CERO) < CERO:
            raise ValidationError({"precio_unitario": "El costo no puede ser negativo."})
        if (self.descuento or CERO) < CERO:
            raise ValidationError({"descuento": "El descuento no puede ser negativo."})
        if (self.descuento or CERO) > (
            (self.cantidad or CERO) * (self.precio_unitario or CERO)
        ):
            raise ValidationError(
                {"descuento": "El descuento no puede superar el valor de la línea."}
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self._completar_desde_producto()
        super().save(*args, **kwargs)

    def _completar_desde_producto(self) -> None:
        producto = getattr(self, "producto", None)
        if producto is None:
            return
        if not self.descripcion:
            self.descripcion = producto.descripcion
        if not self.codigo_principal:
            self.codigo_principal = producto.codigo_principal
        if not self.unidad_medida:
            self.unidad_medida = producto.unidad_medida
        if not self.precio_unitario:
            self.precio_unitario = producto.precio_costo or CERO
        if not self.codigo_porcentaje_iva:
            self.codigo_porcentaje_iva = producto.codigo_porcentaje_iva


# --------------------------------------------------------------- integración


def _hay_inventario() -> bool:
    return apps.is_installed("inventario")


def _hay_contabilidad() -> bool:
    return apps.is_installed("conta_ec.django")


def _referencia_de_inventario(factura: FacturaCompra) -> str:
    return f"COMPRA-{factura.pk}"


def _retirar_movimientos_de_inventario(factura: FacturaCompra) -> List[Any]:
    """Borra los movimientos que puso esta compra, devolviendo la existencia.

    Se borra uno por uno a propósito: ``Movimiento.delete()`` es quien revierte
    la existencia, y un ``QuerySet.delete()`` no llama al ``delete`` del modelo.
    """
    if not _hay_inventario() or not factura.pk:
        return []
    from inventario.models import Movimiento

    movimientos = list(
        Movimiento.objects.filter(referencia=_referencia_de_inventario(factura))
    )
    for movimiento in movimientos:
        movimiento.delete()
    return movimientos


def _sincronizar_inventario(
    factura: FacturaCompra, usuario: Any = None
) -> List[Any]:
    """Mete al inventario los bienes del catálogo que vienen en la compra."""
    if not _hay_inventario():
        return []
    from inventario.models import Movimiento, TipoMovimiento

    _retirar_movimientos_de_inventario(factura)
    referencia = _referencia_de_inventario(factura)
    movimientos: List[Any] = []
    lineas = factura.detalles.select_related("producto").order_by("pk")
    for linea in lineas:
        producto = linea.producto
        if producto is None or producto.es_servicio or not linea.ingresa_inventario:
            continue
        movimientos.append(
            Movimiento.objects.create(
                producto=producto,
                fecha=factura.fecha,
                tipo=TipoMovimiento.ENTRADA.value,
                cantidad=linea.cantidad,
                costo_unitario=linea.precio_unitario,
                motivo=f"Compra {factura.numero_con_guiones} a {factura.proveedor.razon_social}",
                referencia=referencia,
                usuario=usuario,
            )
        )
    return movimientos


def _importes_de_compra(factura: FacturaCompra) -> Dict[str, Any]:
    return {
        "fecha": factura.fecha,
        "concepto": factura.concepto
        or f"Compra a {factura.proveedor.razon_social}",
        "autorizacion": factura.autorizacion,
        "cod_sustento": factura.cod_sustento,
        "forma_pago": factura.forma_pago,
        "base_no_grava": factura.base_no_grava,
        "base_exenta": factura.base_exenta,
        "base_iva_0": factura.base_iva_0,
        "base_iva": factura.base_iva,
        "valor_iva": factura.valor_iva,
        "propina": factura.propina,
        "total": factura.total,
    }


def _sincronizar_contabilidad(
    factura: FacturaCompra, usuario: Any = None, contabilizar: bool = True
) -> Dict[str, Any]:
    """Lleva la compra a ``conta_ec.Compra`` y, si se pide, la contabiliza."""
    resultado: Dict[str, Any] = {
        "compra": None,
        "asiento": None,
        "avisos": [],
    }
    if not _hay_contabilidad():
        return resultado

    from conta_ec.django import servicios as contabilidad
    from conta_ec.django.models import Compra as CompraContable
    from conta_ec.django.models import ConfiguracionContable

    datos = _importes_de_compra(factura)
    existente = CompraContable.objects.filter(
        proveedor=factura.proveedor,
        tipo_comprobante=factura.tipo_comprobante,
        numero=factura.numero,
    ).first()

    if existente is not None and existente.asiento_id:
        cambiado = any(
            abs(
                Decimal(str(getattr(existente, campo) or 0))
                - Decimal(str(valor or 0))
            )
            > _DIFERENCIA
            for campo, valor in datos.items()
            if campo
            in (
                "base_no_grava", "base_exenta", "base_iva_0", "base_iva",
                "valor_iva", "propina", "total",
            )
        )
        if cambiado:
            raise ValidationError(
                "Ya hay una compra contabilizada con ese proveedor, tipo y número. "
                "Anule primero el asiento contable para cambiar los valores."
            )

    if existente is None:
        compra = CompraContable.objects.create(
            proveedor=factura.proveedor,
            tipo_comprobante=factura.tipo_comprobante,
            numero=factura.numero,
            **datos,
        )
    else:
        compra = existente
        for campo, valor in datos.items():
            setattr(compra, campo, valor)
        compra.save()

    if compra.cuenta_id is None:
        config = ConfiguracionContable.activa_actual()
        if config is not None:
            hay_bienes = any(
                linea.producto_id
                and not linea.producto.es_servicio
                and linea.ingresa_inventario
                for linea in factura.detalles.select_related("producto")
            )
            compra.cuenta = (
                (config.cuenta_inventario or config.cuenta_compras_gastos)
                if hay_bienes
                else config.cuenta_compras_gastos
            )
            if compra.cuenta_id:
                compra.save(update_fields=["cuenta", "actualizado"])
    resultado["compra"] = compra

    if contabilizar and compra is not None:
        try:
            asiento = contabilidad.contabilizar_compra(compra, usuario=usuario)
        except ValidationError as error:
            resultado["avisos"].extend(error.messages)
        else:
            resultado["asiento"] = asiento
            if asiento is not None and not factura.contabilizada:
                factura.contabilizada = True
                factura.save(update_fields=["contabilizada", "actualizado"])
    return resultado


def sincronizar_factura_compra(
    factura: FacturaCompra,
    usuario: Any = None,
    contabilizar: bool = True,
) -> Dict[str, Any]:
    """Deja la compra integrada con inventario y contabilidad, sin duplicar nada.

    Suma las líneas, rehace los movimientos de inventario de esa compra (los borra
    y los vuelve a crear, para que editar una compra no deje stock de más) y
    sincroniza su ``conta_ec.Compra``. Es idempotente: llamarla dos veces con los
    mismos datos deja todo igual.
    """
    with transaction.atomic():
        if factura.pk is None:
            factura.save()
        factura.recalcular_totales()
        resultado: Dict[str, Any] = {
            "movimientos": _sincronizar_inventario(factura, usuario=usuario),
            "contabilidad": _sincronizar_contabilidad(
                factura, usuario=usuario, contabilizar=contabilizar
            ),
        }
    return resultado


def retirar_integracion_de_compra(factura: FacturaCompra) -> None:
    """Quita el inventario y la compra contable que aún no tiene asiento."""
    if not factura.pk:
        return
    _retirar_movimientos_de_inventario(factura)
    if not _hay_contabilidad():
        return
    from conta_ec.django.models import Compra as CompraContable

    compra = CompraContable.objects.filter(
        proveedor_id=factura.proveedor_id,
        tipo_comprobante=factura.tipo_comprobante,
        numero=factura.numero,
    ).first()
    if compra is not None and compra.asiento_id is None:
        compra.delete()


def anular_factura_compra(
    factura: FacturaCompra, usuario: Any = None
) -> None:
    """Anula (borra) una factura de compra y revierte lo que integró."""
    with transaction.atomic():
        factura.delete()


@receiver(post_delete, sender=FacturaCompra, dispatch_uid="sri_fe_compra_integracion")
def _al_borrar_compra(sender: Any, instance: FacturaCompra, **kwargs: Any) -> None:
    """Si alguien borra la compra desde el admin, no deja basura en los otros módulos.

    Los movimientos y la compra contable se retiran aquí, nunca antes: si se
    retiraran en :func:`anular_factura_compra` y además el borrado disparara esta
    señal, se intentaría borrar dos veces lo mismo. Es idempotente.
    """
    try:
        retirar_integracion_de_compra(instance)
    except Exception:  # noqa: BLE001 - borrar no debe romperse por un módulo ausente
        return
