"""Administración de Django para la facturación electrónica."""

from __future__ import annotations

import logging
from typing import Any, List

from django.contrib import admin, messages
from django.urls import NoReverseMatch, reverse
from django.utils.html import format_html, format_html_join

from ..excepciones import ErrorFacturacion, ErrorRevision
from . import archivos, avisos, conf, models, services, sri_datos
from .admin_filtros import (
    AdminConAjustes,
    FiltroConCertificado,
    FiltroFechaDesactualizada,
    filtro_emitido,
    filtro_por_fecha,
    filtro_por_importe,
)
from .admin_registro import registrar
from .admin_documentos import *  # noqa: F401,F403  (registra los comprobantes)
from .admin_compras import *  # noqa: F401,F403  (proveedores y compras)
from .forms import ConfiguracionEmisorForm

__all__ = [
    "AjusteDelSriAdmin",
    "ConfiguracionEmisorAdmin",
    "ComprobanteEmitidoAdmin",
    "SecuencialAdmin",
]

logger = logging.getLogger(__name__)


@registrar(models.ConfiguracionEmisor)
class ConfiguracionEmisorAdmin(AdminConAjustes):
    """Datos del contribuyente y carga del archivo de firma.

    Al guardar se abre el ``.p12`` para comprobar la contraseña, la vigencia y que
    el RUC del certificado coincida con el del emisor.
    """

    form = ConfiguracionEmisorForm
    list_display = (
        "nombre", "ruc", "razon_social", "ambiente", "serie",
        "regimen_mostrado", "firma_estado", "activo",
    )
    list_filter = (
        "activo",
        "ambiente",
        "obligado_contabilidad",
        "regimen",
        "categoria",
        FiltroConCertificado,
        filtro_por_fecha("creado", "Alta"),
    )
    search_fields = (
        "nombre", "ruc", "razon_social", "nombre_comercial", "dir_matriz",
        "dir_establecimiento", "estab", "pto_emi", "certificado",
        "contribuyente_especial", "agente_retencion", "regimen", "categoria",
    )
    list_per_page = 50
    fieldsets = (
        ("Identificación", {
            "fields": ("nombre", "activo", "ambiente"),
        }),
        ("Contribuyente", {
            "fields": ("ruc", "consultar_sri", "razon_social", "nombre_comercial",
                       "dir_matriz", "dir_establecimiento"),
            "description": "Escriba el RUC y guarde: el resto de datos del "
                           "contribuyente se consultan en el SRI automáticamente. "
                           "Solo hay que completar lo que no consta en el servicio "
                           "(nombre comercial y direcciones).",
        }),
        ("Establecimiento y punto de emisión", {
            "fields": ("estab", "pto_emi"),
            "description": "La serie del comprobante es establecimiento + punto de "
                           "emisión. No consta en el SRI: indíquelos usted.",
        }),
        ("Obligaciones declaradas en el SRI", {
            "fields": ("obligado_contabilidad", "contribuyente_especial",
                       "agente_retencion", "regimen", "categoria"),
            "description": "Se completan con el catastro del SRI. El SRI solo dice "
                           "si es contribuyente especial o agente de retención, no "
                           "el número de resolución: escríbalo si procede.",
        }),
        ("Campos adicionales de la tienda", {
            "fields": ("campos_adicionales",),
            "description": "Campos que se añaden a todos los comprobantes (hasta 15), "
                           "en formato NOMBRE=VALOR separados por «;»: "
                           "VENDEDOR=JOHNNY; SUCURSAL=NORTE. En cada comprobante puede "
                           "sobrescribirlos o añadir más.",
        }),
        ("Firma electrónica", {
            "fields": ("certificado", "clave_certificado", "firma_diagnostico"),
            "description": "El archivo .p12 y su contraseña se usan para firmar los "
                           "comprobantes. La contraseña se guarda cifrada.",
        }),
        ("Auditoría", {
            "classes": ("collapse",),
            "fields": ("creado", "actualizado"),
        }),
    )
    readonly_fields = ("creado", "actualizado", "firma_diagnostico")
    actions = ("accion_probar_firma", "accion_actualizar_desde_sri")
    save_on_top = True

    def changelist_view(self, request: Any, extra_context: Any = None) -> Any:
        """Avisa en el listado si la firma está vencida o a punto de vencer."""
        _avisar_de_la_firma(self, request)
        return super().changelist_view(request, extra_context)

    @admin.display(description="Serie")
    def serie(self, obj: models.ConfiguracionEmisor) -> str:
        return obj.serie

    @admin.display(description="Régimen")
    def regimen_mostrado(self, obj: models.ConfiguracionEmisor) -> str:
        if not obj.es_rimpe:
            return obj.regimen or "General"
        return f"RIMPE — {obj.categoria}" if obj.categoria else "RIMPE"

    @admin.display(description="Firma")
    def firma_estado(self, obj: models.ConfiguracionEmisor) -> str:
        """Resumen del estado de la firma para el listado (nunca lanza excepción)."""
        if not obj.tiene_certificado:
            return format_html('<span style="color:#a51f1f">{}</span>', "sin archivo")
        if not obj.clave_certificado_cifrada:
            return format_html('<span style="color:#a51f1f">{}</span>', "sin contraseña")

        revisado = obj.revisar_certificado()
        if not revisado.cargado:
            return format_html(
                '<span style="color:#a51f1f">{}</span>',
                (revisado.problemas or ["no se pudo abrir"])[0][:70],
            )
        if revisado.vencido or not revisado.vigente:
            return format_html(
                '<span style="color:#a51f1f">{}</span>', "vencido — no se puede emitir"
            )
        if revisado.avisos:
            return format_html(
                '<span style="color:#8a6d00">{}</span>',
                f"vence en {revisado.dias_restantes} día(s)",
            )
        return format_html('<span style="color:#0a7d33">{}</span>', "válido")

    @admin.display(description="Diagnóstico de la firma")
    def firma_diagnostico(self, obj: models.ConfiguracionEmisor) -> str:
        """Muestra el estado del certificado.

        Nunca lanza excepción: esta función se ejecuta al pintar el formulario y
        un error aquí dejaría la página inutilizable.
        """
        if not obj or not obj.pk:
            return "Guarde la configuración para ver el diagnóstico."
        if not obj.tiene_certificado:
            return "Adjunte el archivo .p12 y guarde para validarlo."
        if not obj.clave_certificado_cifrada:
            return "Escriba la contraseña del certificado y guarde para validarlo."
        revisado = obj.revisar_certificado()
        if not revisado.cargado:
            return format_html(
                '<span style="color:#a51f1f">{}</span>',
                "; ".join(revisado.problemas) or "No se pudo revisar el certificado.",
            )

        aviso = ""
        if revisado.vencido:
            aviso = format_html(
                '<br><b style="color:#a51f1f">{}</b>',
                "VENCIDO: no se puede emitir hasta que renueve la firma.",
            )
        elif revisado.avisos:
            aviso = format_html(
                '<br><b style="color:#8a6d00">{}</b>',
                f"Vence en {revisado.dias_restantes} día(s): renuévelo pronto.",
            )
        return format_html(
            "<b>Titular:</b> {}<br><b>Emisor:</b> {}<br><b>RUC:</b> {}"
            "<br><b>Válido hasta:</b> {} ({} día(s)){}",
            revisado.titular or "—",
            revisado.emisor or "—",
            revisado.ruc or "—",
            revisado.valido_hasta.strftime("%d/%m/%Y") if revisado.valido_hasta else "—",
            revisado.dias_restantes if revisado.dias_restantes is not None else "—",
            aviso,
        )

    @admin.action(description="Probar la firma del certificado")
    def accion_probar_firma(self, request: Any, queryset: Any) -> None:
        for configuracion in queryset:
            try:
                avisos = configuracion.validar_firma()
            except ErrorFacturacion as exc:
                self.message_user(
                    request, f"{configuracion}: {exc}", level=messages.ERROR
                )
                continue
            if avisos:
                for aviso in avisos:
                    self.message_user(request, f"{configuracion}: {aviso}", level=messages.WARNING)
            else:
                self.message_user(
                    request, f"{configuracion}: certificado correcto.", level=messages.SUCCESS
                )

    @admin.action(description="Actualizar los datos desde el SRI")
    def accion_actualizar_desde_sri(self, request: Any, queryset: Any) -> None:
        """Vuelve a consultar el catastro y sobrescribe los datos del contribuyente."""
        actualizadas = 0
        for configuracion in queryset:
            try:
                cambios = sri_datos.completar_configuracion(configuracion, forzar=True)
            except ErrorFacturacion as exc:
                self.message_user(
                    request, f"{configuracion}: {exc}", level=messages.ERROR
                )
                continue
            configuracion.save()
            actualizadas += 1
            if cambios:
                self.message_user(
                    request,
                    f"{configuracion}: actualizado {', '.join(cambios)}.",
                    level=messages.SUCCESS,
                )
            else:
                self.message_user(
                    request, f"{configuracion}: sin cambios.", level=messages.INFO
                )
        if actualizadas:
            self.message_user(
                request,
                f"{actualizadas} configuración(es) consultadas en el SRI.",
                level=messages.SUCCESS,
            )

    def save_model(self, request: Any, obj: models.ConfiguracionEmisor, form: Any, change: bool) -> None:
        super().save_model(request, obj, form, change)

        # Avisos de la consulta al SRI: informan sin bloquear el guardado.
        for aviso in getattr(form, "avisos_sri", []) or []:
            self.message_user(request, aviso, level=messages.WARNING)

        faltan = sri_datos.faltantes_manuales(obj)
        campos_manuales_obligatorios = [
            campo for campo in faltan
            if campo in ("estab", "pto_emi", "ambiente")
        ]
        if not (obj.dir_matriz or "").strip():
            campos_manuales_obligatorios.insert(0, "dir_matriz")
        if campos_manuales_obligatorios:
            self.message_user(
                request,
                "Quedan campos por completar: "
                + ", ".join(campos_manuales_obligatorios),
                level=messages.WARNING,
            )

        # La configuración pudo cambiar: se descarta la caché de cliente y certificado.
        conf.limpiar_cache()


@registrar(models.ComprobanteEmitido)
class ComprobanteEmitidoAdmin(AdminConAjustes):
    """Listado y detalle de los comprobantes emitidos."""

    list_display = (
        "numero_comprobante", "tipo_comprobante", "fecha_emision",
        "razon_social_receptor", "importe_total", "estado_badge",
        "numero_autorizacion", "documento_origen", "archivos_enlazados", "creado",
    )
    list_select_related = ("content_type",)
    list_filter = (
        "estado",
        "tipo_comprobante",
        "ambiente",
        "tipo_emision",
        "configuracion",
        filtro_por_fecha("fecha_emision", "Fecha de emisión"),
        filtro_por_fecha("fecha_autorizacion", "Fecha de autorización"),
        FiltroFechaDesactualizada,
        filtro_por_fecha("creado", "Alta"),
        filtro_por_importe("importe_total", "Importe"),
    )
    search_fields = (
        "clave_acceso", "numero_autorizacion", "razon_social_receptor",
        "identificacion_receptor", "secuencial", "estab", "pto_emi",
        "carpeta", "error", "mensajes", "configuracion__nombre",
        "configuracion__ruc", "configuracion__razon_social",
    )
    date_hierarchy = "fecha_emision"
    ordering = ("-creado",)
    actions = (
        "accion_revisar",
        "accion_emitir",
        "accion_actualizar_fecha",
        "accion_consultar_autorizacion",
    )
    list_per_page = 50

    def changelist_view(self, request: Any, extra_context: Any = None) -> Any:
        """Avisa en el listado si la firma impide emitir."""
        _avisar_de_la_firma(self, request)
        return super().changelist_view(request, extra_context)

    readonly_fields = (
        "clave_acceso", "tipo_comprobante", "ambiente", "tipo_emision",
        "estab", "pto_emi", "secuencial", "fecha_emision", "documento_origen",
        "razon_social_receptor", "identificacion_receptor", "importe_total",
        "estado", "numero_autorizacion", "fecha_autorizacion", "mensajes",
        "intentos", "error", "creado", "actualizado",
        "xml_sin_firma", "xml_firmado", "xml_autorizado",
        "archivos_mostrados", "carpeta", "respuesta_recepcion", "respuesta_autorizacion",
    )
    fieldsets = (
        ("Identificación", {
            "fields": ("clave_acceso", "tipo_comprobante", "ambiente", "tipo_emision",
                       "fecha_emision"),
        }),
        ("Emisión", {
            "fields": ("estab", "pto_emi", "secuencial", "documento_origen"),
        }),
        ("Receptor", {
            "fields": ("razon_social_receptor", "identificacion_receptor", "importe_total"),
        }),
        ("Estado ante el SRI", {
            "fields": ("estado", "numero_autorizacion", "fecha_autorizacion",
                       "intentos", "error", "mensajes"),
        }),
        ("Archivos y respuestas del SRI", {
            "fields": ("archivos_mostrados", "carpeta"),
            "description": "Cada comprobante deja sus XML y las respuestas del SRI "
                           "en una carpeta por año, mes y día dentro de MEDIA_ROOT. "
                           "Se guardan también cuando el SRI lo devuelve o falla el "
                           "envío.",
        }),
        ("XML", {
            "classes": ("collapse",),
            "fields": ("xml_sin_firma", "xml_firmado", "xml_autorizado"),
        }),
        ("Respuestas del SRI", {
            "classes": ("collapse",),
            "fields": ("respuesta_recepcion", "respuesta_autorizacion"),
        }),
        ("Auditoría", {
            "classes": ("collapse",),
            "fields": ("creado", "actualizado"),
        }),
    )

    # ----------------------------------------------------------- archivos

    def get_urls(self) -> List[Any]:
        """Añade la descarga de cada archivo del comprobante."""
        from django.urls import path

        def envolver(vista: Any) -> Any:
            return self.admin_site.admin_view(vista)

        propias = [
            path(
                "<path:object_id>/archivo/<str:nombre>/",
                envolver(self.descargar_archivo),
                name="sri_fe_comprobanteemitido_archivo",
            ),
        ]
        return propias + super().get_urls()

    def descargar_archivo(self, request: Any, object_id: str, nombre: str) -> Any:
        """Devuelve un archivo del comprobante (solo nombres conocidos)."""
        from django.http import FileResponse, Http404

        registro = self.get_object(request, object_id)
        if registro is None:
            raise Http404("El comprobante no existe.")

        if nombre not in archivos.NOMBRES_CONOCIDOS:
            raise Http404(f"Archivo desconocido: {nombre!r}")

        ruta = archivos.ruta_de(registro, nombre)
        if not ruta.is_file():
            raise Http404(f"{nombre} no está guardado en disco.")

        return FileResponse(ruta.open("rb"), as_attachment=True, filename=nombre)

    @admin.display(description="Archivos")
    def archivos_mostrados(self, obj: models.ComprobanteEmitido) -> str:
        """Enlaces de descarga a los XML y a las respuestas del SRI."""
        return self._enlaces_archivos(obj, en_lista=False)

    @admin.display(description="Archivos")
    def archivos_enlazados(self, obj: models.ComprobanteEmitido) -> str:
        return self._enlaces_archivos(obj, en_lista=True)

    def _enlaces_archivos(self, obj: models.ComprobanteEmitido, *, en_lista: bool) -> str:
        if not obj.pk:
            return "—"
        encontrados = archivos.archivos_del_registro(obj)
        if not encontrados:
            return "—"
        if en_lista:
            etiquetas = {"sin_firma.xml": "XML", "firmado.xml": "F", "autorizado.xml": "A",
                         "respuesta_recepcion.xml": "R", "respuesta_autorizacion.xml": "AR",
                         "error.txt": "E"}
            enlaces = [
                format_html(
                    '<a href="{}" title="{}">{}</a>',
                    reverse("admin:sri_fe_comprobanteemitido_archivo",
                            args=[obj.pk, archivo["nombre"]]),
                    archivo["nombre"],
                    etiquetas.get(archivo["nombre"], archivo["nombre"]),
                )
                for archivo in encontrados
            ]
            return format_html(" ".join(["{}"] * len(enlaces)), *enlaces)

        return format_html(
            "<ul style='margin:0;padding-left:1.2em'>{}</ul>",
            format_html_join(
                "",
                "<li><a href='{}'>{}</a> <span style='color:#666'>({})</span></li>",
                (
                    (
                        reverse("admin:sri_fe_comprobanteemitido_archivo",
                                args=[obj.pk, archivo["nombre"]]),
                        archivo["nombre"],
                        archivo["relativa"],
                    )
                    for archivo in encontrados
                ),
            ),
        )

    @admin.display(description="Comprobante", ordering="secuencial")
    def numero_comprobante(self, obj: models.ComprobanteEmitido) -> str:
        return obj.numero_comprobante

    @admin.display(description="Documento de origen")
    def documento_origen(self, obj: models.ComprobanteEmitido) -> str:
        """Enlace al documento que originó el comprobante (factura, nota, guía…)."""
        if not obj.content_type_id or not obj.object_id:
            return "—"
        try:
            url = reverse(
                f"admin:{obj.content_type.app_label}_{obj.content_type.model}_change",
                args=[obj.object_id],
            )
        except NoReverseMatch:  # sin admin propio: se muestra el nombre y ya
            return f"{obj.content_type.name} #{obj.object_id}"
        return format_html(
            '<a href="{}">{} #{}</a>', url, obj.content_type.name, obj.object_id
        )

    @admin.display(description="Estado", ordering="estado")
    def estado_badge(self, obj: models.ComprobanteEmitido) -> str:
        colores = {
            models.EstadoComprobante.AUTORIZADO: "#0a7d33",
            models.EstadoComprobante.RECIBIDO: "#0b5fa5",
            models.EstadoComprobante.EN_PROCESO: "#8a6d00",
            models.EstadoComprobante.BORRADOR: "#555555",
            models.EstadoComprobante.FIRMADO: "#555555",
            models.EstadoComprobante.DEVUELTO: "#a51f1f",
            models.EstadoComprobante.NO_AUTORIZADO: "#a51f1f",
            models.EstadoComprobante.ERROR: "#a51f1f",
        }
        color = colores.get(obj.estado, "#555555")
        return format_html(
            '<strong style="color:{}">{}</strong>', color, obj.get_estado_display()
        )

    @admin.action(description="Revisar antes de emitir (certificado y datos)")
    def accion_revisar(self, request: Any, queryset: Any) -> None:
        """Revisa el certificado y el XML: lo que impide emitir y lo que conviene saber.

        No firma, no envía y no gasta secuenciales: sirve para enterarse antes.
        """
        correctos = 0
        for registro in queryset:
            informe = services.revisar(registro)
            if informe.puede_emitir:
                correctos += 1
                self.message_user(
                    request, informe.resumen(),
                    level=messages.WARNING if informe.avisos else messages.SUCCESS,
                )
                continue
            for problema in informe.problemas:
                self.message_user(
                    request, f"{registro.clave_acceso}: {problema}", level=messages.ERROR
                )
        if correctos:
            self.message_user(
                request, f"{correctos} comprobante(s) listos para emitir.",
                level=messages.SUCCESS,
            )

    @admin.action(description="Actualizar la fecha de emisión al día de hoy")
    def accion_actualizar_fecha(self, request: Any, queryset: Any) -> None:
        """Refecha los comprobantes que quedaron sin enviar de días anteriores.

        La fecha de emisión pasa a ser la del día en que se firma, que es la que
        admite el SRI, y la clave de acceso se recalcula.
        """
        actualizados = 0
        for registro in queryset:
            try:
                anterior = registro.fecha_emision
                services.actualizar_fecha(registro)
            except ErrorFacturacion as exc:
                self.message_user(
                    request, f"{registro.clave_acceso}: {exc}", level=messages.ERROR
                )
                continue
            if registro.fecha_emision != anterior:
                actualizados += 1
                self.message_user(
                    request,
                    f"{registro.numero_comprobante}: fecha de emisión del "
                    f"{anterior:%d/%m/%Y} cambiada al {registro.fecha_emision:%d/%m/%Y} "
                    f"(clave {registro.clave_acceso}).",
                    level=messages.SUCCESS,
                )
        if not actualizados:
            self.message_user(
                request, "No había nada que refechar: ya eran de hoy.",
                level=messages.WARNING,
            )

    @admin.action(description="Firmar, enviar y esperar autorización (Celery)")
    def accion_emitir(
        self, request: Any, queryset: Any
    ) -> None:
        encolados = 0
        for registro in queryset:
            try:
                if services.encolar(registro):
                    encolados += 1
                else:
                    services.procesar(registro)
                    encolados += 1
            except ErrorRevision as exc:
                # La revisión previa impidió emitir: se explica el motivo exacto.
                self.message_user(
                    request,
                    f"{registro.clave_acceso}: {exc}",
                    level=messages.ERROR,
                )
            except ErrorFacturacion as exc:
                self.message_user(
                    request, f"{registro.clave_acceso}: {exc}", level=messages.ERROR
                )
        if encolados:
            self.message_user(
                request, f"{encolados} comprobante(s) en proceso de emisión.",
                level=messages.SUCCESS,
            )

    @admin.action(description="Consultar autorización en el SRI")
    def accion_consultar_autorizacion(self, request: Any, queryset: Any) -> None:
        actualizados = 0
        for registro in queryset:
            try:
                services.autorizar(registro)
                actualizados += 1
            except ErrorFacturacion as exc:
                self.message_user(
                    request, f"{registro.clave_acceso}: {exc}", level=messages.ERROR
                )
        if actualizados:
            self.message_user(
                request, f"{actualizados} comprobante(s) consultados.", level=messages.SUCCESS
            )


def _avisar_de_la_firma(admin_: Any, request: Any) -> None:
    """Deja un aviso en el admin cuando la firma impide emitir o está por vencer.

    Se ejecuta al abrir los listados de configuraciones y de comprobantes: es donde
    se trabaja, así que es donde hay que enterarse de que hay que renovar la firma.
    """
    marcas = getattr(request, "_sri_avisos_de_firma", None)
    if marcas is None:
        marcas = set()
        try:
            request._sri_avisos_de_firma = marcas  # noqa: SLF001 - una vez por petición
        except AttributeError:  # pragma: no cover - peticiones de solo lectura
            return

    try:
        informe = avisos.revisar_firma(con_pendientes=False)
    except Exception as exc:  # noqa: BLE001 - el admin nunca debe romperse
        logger.warning("No se pudo revisar la firma desde el admin: %s", exc)
        return

    for problema in informe["problemas"]:
        if problema in marcas:
            continue
        marcas.add(problema)
        admin_.message_user(request, problema, level=messages.ERROR)
    for aviso in informe["avisos"]:
        if aviso in marcas:
            continue
        marcas.add(aviso)
        admin_.message_user(request, aviso, level=messages.WARNING)


@registrar(models.Secuencial)
class SecuencialAdmin(AdminConAjustes):
    """Contadores de secuenciales por tipo, establecimiento y ambiente."""

    list_display = (
        "tipo_comprobante", "estab", "pto_emi", "ambiente", "serie",
        "ultimo", "siguiente_mostrado", "actualizado",
    )
    list_filter = (
        "tipo_comprobante",
        "ambiente",
        "estab",
        "pto_emi",
        filtro_por_fecha("actualizado", "Último cambio"),
    )
    search_fields = ("tipo_comprobante", "estab", "pto_emi", "ultimo")
    ordering = ("tipo_comprobante", "estab", "pto_emi")
    list_per_page = 50

    @admin.display(description="Serie")
    def serie(self, obj: models.Secuencial) -> str:
        return f"{obj.estab}-{obj.pto_emi}"

    @admin.display(description="Siguiente")
    def siguiente_mostrado(self, obj: models.Secuencial) -> int:
        return obj.ultimo + 1


@registrar(models.AjusteDelSri)
class AjusteDelSriAdmin(admin.ModelAdmin):
    """Los ajustes de la emisión: lo que se cambia sin tocar código.

    La clave **no** se escribe: es la que lee el paquete. Tampoco el tipo, el grupo
    ni la descripción, que vienen de la declaración y se refrescan al migrar. Lo
    único que se cambia es el valor; los secretos, como la clave que cifra la
    contraseña del certificado, no se enseñan.
    """

    list_display = ("clave", "grupo", "valor_mostrado", "tipo", "actualizado")
    list_filter = ("grupo", "tipo")
    search_fields = ("clave", "valor", "descripcion")
    ordering = ("grupo", "orden", "clave")
    readonly_fields = (
        "clave",
        "tipo",
        "grupo",
        "descripcion",
        "orden",
        "editable",
        "actualizado",
    )
    fields = ("clave", "grupo", "tipo", "descripcion", "valor", "orden", "editable", "actualizado")
    save_on_top = True
    list_per_page = 50

    def save_model(self, request: Any, obj: Any, form: Any, change: bool) -> None:
        """Al cambiar un ajuste, se suelta lo que quedó leído de la base.

        Los ajustes se leen una vez por proceso y se guardan en memoria. Sin esto,
        cambiar el ambiente a producción —o cualquier otro ajuste— en el admin no
        surtía efecto hasta reiniciar el servicio, así que la factura seguía
        saliendo contra las pruebas.
        """
        super().save_model(request, obj, form, change)
        conf.limpiar_cache()

    @admin.display(description="valor")
    def valor_mostrado(self, obj: models.AjusteDelSri) -> str:
        """El valor, salvo el de los ajustes que no se enseñan."""
        if not obj.editable:
            return "— guardado, oculto —"
        return obj.valor

    def has_add_permission(self, request: Any) -> bool:
        # Los declara el paquete; se cambian, no se inventan.
        return False

    def has_delete_permission(self, request: Any, obj: Any = None) -> bool:
        # Y tampoco se borran: volverían a aparecer al migrar.
        return False
