# SismoAnálisis Chile — Web App v0.7

Monitor sismológico web de investigación para Chile. No requiere instalar Python ni ObsPy en el computador del usuario. El procesamiento se ejecuta en Render y el navegador muestra el estado, las estaciones, las señales recientes, las detecciones y las soluciones preliminares.

## Base automática de la v0.5

- Descubre automáticamente estaciones y canales del CSN en el dominio geográfico chileno (17–57° S; 66–80° O).
- Lee el monitor público de SeedLink del CSN para intentar identificar estaciones con latencia reciente y lo cruza con el inventario FDSN.
- Intenta una conexión SeedLink TCP desde el servidor (`SEEDLINK_HOST`, `SEEDLINK_PORT`). Si está disponible, recibe MiniSEED en flujo continuo usando ObsPy EasySeedLink.
- Si SeedLink no es accesible desde el alojamiento, activa un respaldo FDSN DataSelect automático con ventanas solapadas, sin exigir selección manual de estaciones. Este respaldo es de actualización periódica, NO es un flujo continuo ni tiene la misma latencia que SeedLink.
- Procesa canales verticales y horizontales, mantiene búferes por canal, propone candidatos P/S mediante STA/LTA + AIC y evita duplicados.
- Asocia llegadas de varias estaciones e intenta una localización hipocentral TauP IASP91. Solo muestra eventos con criterios preliminares de convergencia, residuales, GAP y condición numérica; siempre requieren revisión.
- Emite el estado por WebSocket al navegador. Se requiere mantener abierta la pestaña durante la sesión.
- Conserva el análisis manual, selección de estaciones, revisión de fases, exportación y mapa.

## Configuración de SeedLink: dato importante

El host configurado inicialmente es `eew.csn.uchile.cl` y el puerto `18000`, que es el puerto TCP por defecto del protocolo SeedLink sin cifrar. **El monitor web público del CSN demuestra que existe un sistema SeedLink y muestra latencias, pero no publica expresamente en su página la dirección/puerto autorizados para clientes externos. Por tanto, el acceso TCP desde Render no se considera confirmado hasta que el panel muestre `SEEDLINK · FLUJO CONTINUO`.**

Si el CSN utiliza otro host/puerto o restringe clientes externos, Render probará el endpoint configurado y caerá automáticamente al modo FDSN. Para cambiarlo, ajusta `SEEDLINK_HOST` y `SEEDLINK_PORT` en Environment de Render cuando el CSN confirme los datos de acceso.

## Despliegue en Render

- Runtime: Python 3
- Build command: `pip install -r requirements.txt`
- Start command: `uvicorn app:app --host 0.0.0.0 --port $PORT`
- Health check path: `/api/ready` (consulta local rápida, sin depender del CSN)
- WebSocket: `/ws/monitor`

El `render.yaml` incluye variables iniciales. No necesitas crear un nuevo servicio: sube el contenido de esta carpeta al repositorio actual y Render desplegará el commit.

## Uso

1. Abre la aplicación y pulsa **Iniciar monitor nacional**. No hay que escoger estaciones.
2. El servidor consulta el inventario, intenta identificar estaciones recientes y prueba SeedLink.
3. Si SeedLink conecta, la interfaz mostrará `SEEDLINK · FLUJO CONTINUO` y comenzarán a recibirse paquetes MiniSEED.
4. Si SeedLink no conecta, la interfaz mostrará `FDSN · VENTANAS AUTOMÁTICAS` y hará consultas automáticas por ventanas a una muestra geográficamente distribuida de hasta 12 estaciones.
5. Revisa el panel de actividad, trazas, candidatos P/S y eventos preliminares. Exporta el historial JSON.

El respaldo FDSN está acotado para reducir consumo: 12 estaciones por ciclo, ventanas de 70 s y un intervalo objetivo de 60 s. Si las respuestas tardan más, los ciclos se espacian para no solaparse.

## Límites y calidad científica

- No calcula ML, mb, Ms ni Mw: no se ha validado una implementación Wood-Anderson ni una calibración/atenuación regional para Chile.
- IASP91 es un modelo global, no un modelo regional chileno de corteza/subducción.
- Las detecciones STA/LTA + AIC y las asociaciones son experimentales; el detector puede producir falsos positivos por ruido, eventos culturales o transitorios instrumentales.
- La localización automática es un candidato preliminar; requiere revisión de fases, geometría, residuales, profundidad e incertidumbre. No sustituye al CSN.
- No es alerta temprana, no es un catálogo oficial ni un servicio operacional.
- Si el servidor SeedLink no autoriza clientes externos, solo funcionará la ruta de respaldo FDSN.
- Render Free puede reiniciar o suspender el servicio si queda inactivo. La conexión WebSocket con keepalive mantiene la sesión activa durante su uso, pero no garantiza operación 24/7 ni evita el límite mensual de 750 horas incluido.
- El sistema no conserva los datos entre reinicios. El historial se exporta desde el navegador.

## Endpoints

- `GET /api/ready` y `/api/health` — estado local rápido; no esperan al CSN.
- `GET /api/health/sources` — diagnóstico opcional de conectividad FDSN (no se usa en los health checks).
- `GET /api/monitor/config` — parámetros efectivos del motor automático.
- `GET /api/stations` — consulta manual de inventario.
- `POST /api/analyze` — análisis manual de ventanas MiniSEED.
- `POST /api/locate` — localización manual con picks confirmados.
- `WS /ws/monitor` — sesión automática: descubrimiento, SeedLink y respaldo FDSN.
- `POST /api/monitor/cycle` y `/api/monitor/locate` — endpoints experimentales conservados de v0.4 para compatibilidad.

## Fuentes

- Monitor público SeedLink del CSN: https://eew.csn.uchile.cl/seedlink/
- FDSN Station: https://eew.csn.uchile.cl/fdsnws/station/1/
- FDSN DataSelect: https://eew.csn.uchile.cl/fdsnws/dataselect/1/
- FDSN Availability: https://eew.csn.uchile.cl/fdsnws/availability/1/
- GlobalQuake Station Monitor (referencia conceptual): https://globalquake.net/es/guide/features/station-monitor
- Documentación de SeedLink: https://fdsn-docs.readthedocs.io/projects/seedlink/en/stable/protocol.html
- Render WebSockets: https://render.com/docs/websocket
- Render Free: https://render.com/docs/free


## Mejoras del mapa nacional y adquisición

- El mapa de Chile es ahora la vista principal; eventos, estaciones, estado de adquisición y señales recientes aparecen en paneles laterales.
- Los eventos de la lista se pueden enfocar directamente en el mapa; los marcadores distinguen estaciones que reciben datos, estaciones reportadas activas e inactivas.
- El mapa no reajusta automáticamente el zoom en cada paquete recibido.
- El inventario de estaciones se solicita en formato FDSN `text` compacto en vez de descargar StationXML completo; se mantiene un fallback XML por compatibilidad.
- Inventario y latencias SeedLink se consultan en paralelo y el resultado se cachea por 15 minutos.
- Para reducir tiempo de suscripción y carga de CPU, el límite por defecto pasa a 28 estaciones SeedLink y 12 estaciones en respaldo FDSN, seleccionando un componente vertical y uno horizontal por estación para el respaldo.
- La prueba inicial TCP SeedLink se reduce a 3,5 s antes de activar el respaldo FDSN.
- Render utiliza `/api/ready` como health check local, sin esperar respuestas de los servidores externos del CSN.

Estos ajustes reducen operaciones y retrasos, pero la primera consulta al CSN puede seguir tardando según la disponibilidad del servicio. Render Free también puede presentar cold starts tras inactividad.


## v0.7 — Umbrales de asociación ajustables

- Mapa nacional como elemento principal con visualización de estaciones y detecciones P/S candidatas en su ubicación real.
- Controles de mínimo y máximo de estaciones para intentar una localización automática (mínimo configurable 3–20; máximo configurable hasta 28).
- El asociador exige al menos el mínimo de estaciones con fase P y al menos una fase S compatible. Si hay más estaciones que el máximo, limita el cálculo a las de mayor puntuación STA/LTA, conservando ambas fases compatibles por estación.
- El mapa muestra el progreso de asociación (estaciones detectadas / mínimo necesario).
- La solución solo se presenta como preliminar si además cumple los controles de convergencia, residuos, GAP y condicionamiento ya existentes.

Los umbrales son filtros operativos experimentales, no un estándar de localización oficial. El número mínimo requerido depende de la geometría, la calidad de picks y el modelo de velocidades; aun cumpliendo el conteo, una solución puede ser rechazada por controles de calidad.


## Ajuste cartográfico de la v0.7

- La vista principal ofrece dos fondos Esri seleccionables desde el control de capas de Leaflet: Satélite (World Imagery) y Topográfico (World Topographic Map).
- Se amplía el mapa para ocupar la mayor parte del área operativa en escritorio y una parte dominante de la vista móvil.
- El zoom se amplía hasta nivel 18 y sus controles se ubican abajo a la derecha para no cubrir el panel de asociación.
- No se superpone una marca de agua sobre las imágenes. Se conserva la atribución pequeña y legible de Esri y de los proveedores de datos en la esquina inferior del mapa, porque es un requisito de uso de estos servicios.
- Los servicios de teselas se consumen directamente desde Esri; no se requiere una API key para estas capas raster públicas, pero deben respetarse sus términos, disponibilidad y límites de uso.

Fuentes cartográficas:
- Esri World Imagery: https://www.arcgis.com/home/item.html?id=10df2279f9684e4a9f6a7f08febac2a9
- Esri World Topographic Map: https://www.arcgis.com/home/item.html?id=6e850093c837475e8c23d905ac43b7d0
- Requisitos de atribución Esri: https://developers.arcgis.com/terms/attribution/
