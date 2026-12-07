# SismoAnálisis Chile — Web App v0.9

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

## Magnitudes experimentales v0.8

El flujo calcula primero ML para seleccionar la rama operativa solicitada: **ML si ML preliminar < 4,5; Mw espectral Brune si ML preliminar ≥ 4,5**. El valor exacto 4,5 entra en la rama Mw. Este umbral es una regla configurada para esta aplicación, no un umbral publicado por el artículo del CSN.

### ML · Magnitud local

- Corrige la respuesta instrumental de cada componente horizontal a desplazamiento del suelo mediante StationXML.
- Simula un Wood–Anderson de período libre 0,8 s.
- Por estación, selecciona la amplitud cero-a-pico mayor en las ventanas P/S; limita la selección a estaciones con distancia epicentral <600 km y promedia las amplitudes corregidas.
- Referencia del artículo CSN: M=0 corresponde a 0,001 mm a 100 km.
- Para introducir una corrección explícita por distancia, esta versión usa la relación de Bakun & Joyner (1984), n=1 y K=0,00301 km⁻¹, formulada para California central: `ML = log10(A_WA_mm) + log10(R/100) + 0.00301(R−100) + 3`, con R hipocentral en km. La selección de estaciones usa distancia epicentral <600 km según la descripción del CSN; el término de atenuación de Bakun–Joyner usa distancia hipocentral. **Este término no está calibrado para Chile**; no se presenta como fórmula oficial del CSN. Se requieren coeficientes y correcciones de estación regionales para una magnitud chilena validada.
- Requiere al menos tres estaciones con respuestas y amplitudes válidas.
- La simulación utiliza la respuesta Wood–Anderson en su configuración de período natural aproximado de 0,8 s y sensibilidad 2080, con entrada de desplazamiento del suelo.

### Mw · Modelo espectral de Brune

- Usa el espectro de desplazamiento de la onda S corregido por respuesta, comparado con una ventana de ruido previa a P.
- Ajusta un modelo omega-cuadrado con atenuación Q para estimar Ω₀ y frecuencia de esquina.
- Calcula momento escalar con parámetros asumidos de densidad, velocidad S, Q, radiación y superficie libre; convierte el momento a Mw mediante `Mw = (2/3) log10(M0[dyn·cm]) − 10.7`.
- El ajuste espectral Brune se ejecuta solo después de obtener ML preliminar >=4,5; los eventos que quedan en la rama ML no consumen ese procesamiento adicional.
- Requiere al menos tres estaciones con espectros S válidos y SNR suficiente.
- Es un estimador Brune experimental para magnitudes de momento de rango intermedio. Para grandes terremotos el CSN también describe fase W/Mww; esta versión **no implementa W-phase ni Mww**.

### Alcance

Las metodologías siguen los procedimientos descritos por el CSN (Wood–Anderson para ML; espectro de desplazamiento y Brune para Mw), pero algunos coeficientes y parámetros no vienen dados por el artículo y se muestran como supuestos explícitos. Las magnitudes necesitan validación retrospectiva con eventos del catálogo CSN, ajuste regional de atenuación y revisión instrumental antes de cualquier uso científico operacional.

## Límites y calidad científica

- Ninguna magnitud se presenta como magnitud oficial del CSN. La corrección de atenuación ML usada es genérica y no está calibrada para Chile; Mw Brune utiliza parámetros asumidos y no sustituye W-phase/Mww.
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


## v0.8 — Magnitudes experimentales ML y Mw

La versión 0.8 incorpora un cálculo de magnitud posterior a una localización automática aceptada por los controles de calidad. El cálculo se ejecuta en segundo plano para no bloquear la recepción SeedLink/FDSN.

### Rama ML para estimaciones bajo 4.5

- La traza debe contar con respuesta instrumental StationXML válida. Se elimina la respuesta para recuperar desplazamiento del suelo y luego se simula el instrumento Wood–Anderson.
- Se utiliza el período libre de 0,8 s y sensibilidad 2080; la amplitud se toma en ventanas asociadas a los picks P y S.
- Se consideran estaciones a menos de 600 km de distancia epicentral y se selecciona la mayor amplitud P/S disponible por estación; se requiere un mínimo interno de tres estaciones con respuesta válida.
- Se usa como corrección provisional la relación de Bakun & Joyner (1984), también documentada en la referencia de `obspy.signal.invsim.estimate_magnitude`: `ML = log10(A_WA_mm) + log10(R/100) + 0.00301*(R-100) + 3`. El coeficiente de atenuación procede de una calibración de California, no de una curva regional chilena. Por ello esta salida se etiqueta como `ML experimental · atenuación no calibrada para Chile`, no como ML oficial CSN.

### Rama Mw para estimaciones desde 4.5

- Primero se obtiene ML para seleccionar la rama operativa solicitada. Si ML preliminar es igual o superior a 4.5, se intenta una estimación de momento escalar a partir del espectro de desplazamiento de ondas S, ajustando un modelo Brune omega-cuadrado.
- El ajuste utiliza solo trazas con respuesta válida, muestras suficientes, SNR y calidad espectral mínima. Se calcula el momento por estación y se agrega mediante la mediana de al menos tres estaciones.
- Se convierte el momento a dyn·cm y se calcula `Mw = (2/3) log10(M0[dyn·cm]) - 10.7`. Los parámetros de densidad, velocidad de corte, Qs, radiación y superficie libre son hipótesis explícitas del prototipo, no parámetros regionales validados por el CSN.
- Para Mw estimada de 6.5 o superior se muestra advertencia de que se requiere W-phase/Mww o una inversión de tensor de momento; esa metodología no está implementada.
- Si no hay suficientes espectros, Mw queda como no disponible y no se marca una magnitud preferida; ML queda solo como referencia preliminar de selección y se informa el motivo.

### Interpretación del umbral 4.5

El umbral 4.5 es un selector operativo solicitado para esta aplicación. **No está definido en el artículo del CSN**. El artículo indica que ML se satura del orden de magnitud 6 y que Mw se estima mediante espectros de señal o fase W; la estimación ML puede tener incertidumbre y sesgo regional, de modo que los eventos cercanos a 4.5 requieren especial cautela. El sistema muestra ese aviso si la ML está entre 4.3 y 4.7.

### Interfaz

- Se conserva el mapa nacional como elemento principal y se agregan tarjetas flotantes de evento activo e inspector de estación, inspiradas en el HTML de referencia compartido por el usuario.
- La tarjeta de evento muestra ML, Mw, magnitud preferida, profundidad, estaciones y RMS.
- El inspector de estación muestra datos reales recibidos, canal, latencia y una forma de onda reciente. No se incorporan estaciones, magnitudes, PGA, tiempos o eventos ficticios de la maqueta de referencia.
- Las magnitudes se reflejan en el mapa, el historial de eventos y el JSON exportado.

Fuentes metodológicas:
- CSN, “Fórmulas para estimar la magnitud de un sismo”: https://www.csn.uchile.cl/formulas-para-estimar-la-magnitud/
- CSN, Glosario de magnitudes: https://www.csn.uchile.cl/sismologia/glosario/
- CSN, Memoria 2013–2015, desarrollo de estimación rápida de Mw mediante espectros de desplazamiento: https://www.csn.uchile.cl/wp-content/uploads/2016/06/MEMORIA-CSN-2013-2015.pdf
- ObsPy, implementación de corrección de distancia Bakun & Joyner: https://docs.obspy.org/packages/autogen/obspy.signal.invsim.estimate_magnitude.html

Advertencia: el motor requiere pruebas con datos de eventos reales, respuestas instrumentales de la red CSN y comparación sistemática con magnitudes publicadas por CSN. Los resultados actuales son experimentales y no deben usarse para alerta, decisiones de emergencia ni difusión como dato oficial.


## v0.9 — Mww mediante catálogo W-phase publicado por el CSN

La versión 0.9 añade una tercera magnitud independiente: **Mww**, derivada de la inversión de fase W. Esta versión no implementa por sí misma el tensor de momento W-phase; consulta el catálogo público de tensores del CSN y asocia una solución ya publicada con el evento preliminar de la aplicación.

- Fuente: https://www.csn.uchile.cl/focalmechanism/ y la ficha de detalle W-phase enlazada para el evento.
- El emparejamiento exige simultáneamente una diferencia temporal no mayor a 120 segundos y una separación epicentral no mayor a 100 km entre el evento preliminar y el evento del catálogo. Estos límites son filtros de asociación conservadores de esta aplicación, no criterios oficiales del CSN.
- La ficha de detalle se interpreta usando la solución W-phase más reciente publicada, incluyendo Mw, centroide y hora de creación.
- Si no existe coincidencia, si la ficha aún no contiene una solución o si el catálogo no está disponible, **Mww permanece sin valor**. Nunca se copia una Mw Brune bajo la etiqueta Mww.
- Para eventos con ML preliminar ≥4,5, la aplicación busca Mww en el catálogo CSN. Si no está disponible, conserva Mw Brune como estimación experimental de respaldo para ML <6,5. Para ML ≥6,5, Mw Brune queda solo como diagnóstico y no se selecciona una magnitud preferida si Mww aún no está publicada.
- El catálogo se vuelve a consultar después de 5 minutos y hasta cinco veces adicionales, porque las soluciones W-phase pueden actualizarse después de la localización inicial. El reintento se cancela al detener la sesión del monitor.
- El panel del evento muestra ML, Mw y Mww por separado, y ofrece un enlace a la ficha W-phase del CSN cuando existe coincidencia.
- `GET /api/magnitude/wphase/status` permite comprobar si Render puede leer el catálogo, cuántos eventos reconoció y cuál es el evento más reciente disponible. Este diagnóstico no interviene en el health check de Render.

### Distinción metodológica importante

El CSN describe la fase W como una señal de período largo (aprox. 200–1000 s), visible en registros de banda ancha a distancias superiores a 5° y situada entre las llegadas P y S. La inversión W permite obtener tensor de momento, mecanismo focal, centroide y magnitud. En consecuencia, Mww no es una transformación algebraica de ML ni el resultado del ajuste espectral Brune.

El umbral operativo 4,5 permanece como decisión de la aplicación, no como límite de magnitud oficial del CSN. La magnitud de momento Brune continúa etiquetada `Mw`; solo la solución W-phase publicada por el CSN se muestra como `Mww`.

Fuentes:
- CSN, fórmulas para estimar magnitud: https://www.csn.uchile.cl/formulas-para-estimar-la-magnitud/
- CSN, explicación de fase W: https://www.csn.uchile.cl/fase-w/
- CSN, catálogo de tensores W-phase: https://www.csn.uchile.cl/focalmechanism/
- CSN, preguntas frecuentes sobre ML, Mw y Mww: https://www.sismologia.cl/informacion/preguntas-frecuentes.html
- USGS, tipos de magnitud y Mww: https://www.usgs.gov/programs/earthquake-hazards/magnitude-types

## Límites de validación v0.9

- La consulta del catálogo W-phase requiere que el servidor Render pueda resolver y acceder a `www.csn.uchile.cl`.
- La coincidencia Mww se basa en tiempo y coordenadas; las tolerancias están diseñadas para reducir falsos emparejamientos, pero todo resultado debe revisarse en la ficha enlazada del CSN.
- Si el catálogo público está atrasado o aún no contiene el evento, la aplicación no puede fabricar Mww.
- La app no contiene el motor de inversión W-phase del CSN ni su base de funciones de Green. Para producir una Mww independiente habría que integrar y validar un sistema completo de inversión de tensor de momento con funciones de Green regionales/globales adecuadas.
