# CoruñaBus · Actualizaciones GTFS

Este repositorio publica automáticamente, en GitHub Pages, los horarios oficiales del autobús urbano de A Coruña en formato GTFS. La app CoruñaBus los usa para mantener sus horarios al día sin publicar una versión nueva. El código de la app **no** está en este repositorio.

## Fuente de los datos y atribución

- **Origen:** Punto de Acceso Nacional de transporte multimodal (NAP) del Ministerio de Transportes y Movilidad Sostenible (MITRAMS).
- **Conjunto de datos:** 1376 · Autobús urbano de la Coruña — https://nap.transportes.gob.es/ConjuntoDato/Detail/1376
- **Licencia:** condiciones de uso de los datos del NAP — https://nap.transportes.gob.es/licencia-datos

Los datos se republican **sin modificar**: el ZIP publicado es byte a byte el que entrega el NAP y su SHA-256 figura en el manifiesto. CoruñaBus no está afiliada ni respaldada por MITRAMS ni por la Compañía de Tranvías de La Coruña.

## Cómo funciona

1. Cada día a las 05:17 UTC (o a mano con *Actions › Publish GTFS › Run workflow*), el flujo `.github/workflows/publish-gtfs.yml` ejecuta `scripts/publish_gtfs.py`.
2. El script descarga el GTFS del NAP con la clave guardada como secreto `NAP_API_KEY` y lo valida:
   - comprueba que el ZIP está íntegro y tiene los ficheros obligatorios;
   - comprueba que las paradas están en A Coruña, la integridad entre líneas y viajes, y las fechas de servicio.
3. Solo si el archivo es **nuevo y válido**, se despliega en GitHub Pages:
   - `manifest.json`: versión, URL, tamaño, SHA-256 y vigencia;
   - `gtfs/gtfs_coruna-<sha12>.zip`.
4. Si es el mismo archivo, uno más antiguo o falla algo, **no se despliega nada** y la versión anterior sigue publicada.

Manifiesto: https://alisva-dot.github.io/corunabus-gtfs-updates/manifest.json

La app comprueba el manifiesto como mucho cada 12 horas. Antes de instalar los horarios nuevos verifica tamaño y SHA-256 y valida el GTFS completo. Si algo no cuadra, conserva los horarios que ya tenía.

## Configuración (una sola vez)

1. *Settings › Secrets and variables › Actions › New repository secret*: `NAP_API_KEY` con la clave de la API del NAP. **Nunca** la escribas en un archivo de este repositorio.
2. *Settings › Pages › Build and deployment › Source*: **GitHub Actions**.
3. Opcional: si la URL de descarga del NAP cambia, crea en *Variables* una variable `NAP_DOWNLOAD_URL` con la nueva.

Este repositorio no contiene claves, ni archivos GTFS, ni seguimiento de ningún tipo. Los ZIP y el manifiesto los genera el flujo en cada ejecución y no se guardan en el historial de Git.
