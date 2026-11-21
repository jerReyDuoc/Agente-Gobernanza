# Habilidad: Generar Documento de Consentimiento (Ley 21.719)

## Descripción
Esta habilidad permite generar un documento legal de consentimiento para el tratamiento de datos personales, alineado con los estándares de la Ley 21.719 de Chile.

## Instrucciones para el Agente
1. Solicita el nombre del titular y la finalidad del tratamiento.
2. Utiliza la plantilla HTML base (`plantilla.html`).
3. Reemplaza las variables `{{nombre}}`, `{{finalidad}}` y `{{empresa}}` (variable de entorno EMPRESA_NOMBRE).
4. Devuelve el código HTML resultante.

## Reglas
- La finalidad debe ser específica y explícita: se rechaza "cualquier finalidad".
- La plantilla incluye responsable, finalidad, plazo de conservación, derechos del titular
  (Acceso, Rectificación, Supresión, Oposición, Portabilidad y Bloqueo), revocación y seguridad,
  para cumplir el checklist de la skill `evaluar_documento`.