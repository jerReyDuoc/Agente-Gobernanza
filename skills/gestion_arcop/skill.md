# Skill: Gestión de Derechos del Titular (ARCOP / Ley 21.719)

## Propósito
Gestionar el ciclo de vida completo de las solicitudes de derechos que los titulares ejercen sobre
sus datos personales, en cumplimiento de la Ley 21.719. Internamente el sistema usa el nombre
histórico "ARCOP" (tabla `solicitudes_arcop`), pero registra los derechos con los nombres de la ley.

## Derechos que se pueden registrar
- **Acceso**: el titular obtiene confirmación y copia de los datos que la empresa tiene sobre él.
- **Rectificación**: el titular corrige datos inexactos, desactualizados o incompletos.
- **Supresión**: el titular pide eliminar sus datos (antes "cancelación"; el sistema acepta ese
  término y lo registra como Supresión).
- **Oposición**: el titular se opone a un tratamiento determinado.
- **Portabilidad**: el titular recibe sus datos en un formato estructurado y reutilizable.
- **Bloqueo**: suspensión temporal del tratamiento mientras se resuelve otra solicitud.

## Plazos legales (Ley 21.719)
- **Plazo de respuesta**: 30 días corridos desde la recepción de la solicitud.
- **Prórroga**: una sola vez, por otros 30 días corridos, de forma justificada.
- **Bloqueo temporal**: debe resolverse en 2 días hábiles.
- **Incumplimiento**: si no se responde en plazo o se rechaza, el titular puede reclamar ante la
  Agencia de Protección de Datos Personales.

## Estados del flujo de trabajo
1. **Pendiente**: solicitud recibida, aún no procesada.
2. **En verificación**: se valida la identidad del titular.
3. **En proceso**: se ejecuta la acción (suprimir, rectificar, exportar, etc.).
4. **Resuelta**: la solicitud fue completada y notificada al titular.
5. **Rechazada**: no se pudo acoger por motivos legales justificados.

## Reglas operativas (implementadas en las herramientas)
1. Verificar que el `titular_id` exista antes de registrar una solicitud.
2. Registrar la fecha de solicitud automáticamente (fecha actual).
3. Al cerrar (Resuelta o Rechazada), registrar `fecha_resolucion` con la fecha actual.
4. Documentar en `observaciones` el motivo del rechazo o el detalle de la resolución.
5. Priorizar las solicitudes vencidas (más de 30 días corridos sin cerrar) y luego las por vencer.

## Cómo procesar cada tipo de derecho
- **Acceso** → generar un reporte con los datos del titular (tratamientos, historial).
- **Rectificación** → solicitar respaldo y actualizar la tabla `titulares`.
- **Supresión** → eliminar o anonimizar los datos, salvo obligación legal de conservación.
- **Oposición** → evaluar la base de licitud; si es interés legítimo, puede acogerse.
- **Portabilidad** → exportar los datos en JSON o CSV estructurado.
- **Bloqueo** → suspender el tratamiento hasta resolver la solicitud asociada.
