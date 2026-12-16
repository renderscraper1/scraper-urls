# Extractor de URLs por EAN

Extractor incremental que busca fichas de producto por EAN, verifica el identificador en la información del producto y publica únicamente URLs de tiendas clasificadas como comerciales.

## Flujo

1. Lee EANs válidos de 13 dígitos desde Supabase y valida el dígito de control.
2. Selecciona EANs nuevos o cuyo reintento ya venció.
3. Busca resultados exactos en Yahoo Argentina.
4. Normaliza URLs, quita parámetros de tracking y conserva parámetros funcionales.
5. Verifica cada URL final después de las redirecciones. El EAN debe estar vinculado al producto en JSON-LD, metadatos de identificador o una ficha de producto con evidencia contextual.
6. Agrupa las relaciones por URL canónica, conservando todos los EAN asociados.
7. Clasifica el dominio:
   - \`RETAIL\`: URL aprobada y publicada en el histórico principal.
   - \`NON_RETAIL\`: comparadores, agregadores, directorios, bases de datos y otros sitios no transaccionales. Se conservan en cuarentena de descartes y se omiten en futuras búsquedas.
   - \`UNKNOWN\`: resultado no concluyente, timeout o falta de evidencia. Se mantiene en revisión y se reintenta; nunca se interpreta automáticamente como tienda falsa.
8. Guarda el estado y los resultados mediante escritura atómica.

## Archivos de salida

El JSON principal conserva las claves de compatibilidad:

- \`urls_con_ean_verificado.json\`: \`tiendas_agrupadas\` y \`todas_las_urls_verificadas\`.
- \`urls_verificadas.txt\`: listado de URLs aprobadas para el pipeline consumidor.
- \`ean_processing_state.json\`: estado y próxima fecha de reintento de cada EAN.
- \`store_classification_state.json\`: clasificación persistente por dominio.
- \`urls_en_revision.json\`: URLs válidas a nivel de producto cuyo dominio no pudo confirmarse.
- \`urls_descartadas.json\`: URLs de dominios confirmados como no comerciales.
- \`backups/\`: copia única del JSON/TXT original antes de la primera migración de calidad.

Los estados persistentes se guardan en el repositorio consumidor \`scraper-normalizador-cloud-test\` por el workflow existente. El formato de los dos archivos principales se mantiene para no romper el pipeline siguiente.

## Variables de entorno

| Variable | Uso | Predeterminado |
|---|---|---:|
| \`SUPABASE_URL\` | URL de Supabase | Obligatoria |
| \`SUPABASE_KEY\` | Clave Supabase | Obligatoria |
| \`GEMINI_API_KEY\` | Clasificación de dominios | Sin valor |
| \`TELEGRAM_BOT_TOKEN\` | Notificación Telegram | Opcional |
| \`TELEGRAM_CHAT_ID\` | Destino Telegram | Opcional |
| \`CANTIDAD_EANS\` | EAN por ejecución (máximo 500) | 40 |
| \`VERIFICATION_WORKERS\` | Verificaciones paralelas (máximo 10) | 5 |
| \`YAHOO_PAUSE_MIN\` | Pausa mínima entre búsquedas | 3.0 s |
| \`YAHOO_PAUSE_MAX\` | Pausa máxima entre búsquedas | 6.0 s |
| `GEMINI_MAX_STORES_PER_RUN` | Máximo de dominios a clasificar por corrida (1–50) | 20 |

## Ejecución y pruebas

El workflow \`.github/workflows/extractor_urls.yml\` conserva la ejecución programada diaria y el disparo manual. Las ejecuciones de ese workflow se serializan para evitar dos procesos que escriban el mismo histórico a la vez.

Antes de buscar datos o modificar el histórico se ejecutan:

\`\`\`bash
python -m py_compile main_extractor.py extractor_core.py
python -m unittest discover -s tests -v
\`\`\`

También existe un workflow independiente para ejecutar estas pruebas en cada push y pull request.

## Recuperación

No borrar \`ean_processing_state.json\`, \`store_classification_state.json\` ni los archivos de cuarentena si se quiere conservar el comportamiento incremental. Para reconstruir el histórico original de URLs, usar los archivos de \`backups/\`. Si un JSON persistente está corrupto o no se puede leer, el proceso se detiene sin sobrescribirlo.
