# SismoAnálisis Chile — Web App v0.4 — Monitoreo automático por sesión

Aplicación web alojada para analizar formas de onda reales de la Red Sismológica Nacional mediante los servicios FDSN del CSN. El usuario final solo necesita un navegador: **no debe instalar Python, ObsPy ni ningún programa en su computador**. Python, ObsPy y SciPy se ejecutan únicamente en el servidor remoto.

## Funciones

- Consulta de estaciones/canales del CSN mediante FDSN Station.
- Modo Monitor por sesión: consultas periódicas a ventanas recientes FDSN DataSelect desde el navegador.
- Detección experimental de candidatos P/S por STA/LTA + refinamiento AIC en ventanas cortas.
- Intento de localización automática conservador cuando hay al menos cuatro estaciones con fases P y una fase S, con etiqueta de revisión y controles de calidad.
- Historial de monitor y exportación JSON local desde el navegador.
- Descarga de MiniSEED mediante FDSN DataSelect.
- Procesamiento con ObsPy, filtrado y corrección instrumental cuando los metadatos lo permiten.
- Detección preliminar STA/LTA + AIC y revisión manual obligatoria de picks P/S.
- Localización hipocentral experimental con TauP (IASP91/AK135).
- Diagnósticos de residuos, RMS, gap azimutal, condición numérica e incertidumbre formal indicativa.
- Mapa de estaciones y epicentro preliminar.
- Exportación JSON del análisis.

## Despliegue recomendado: Render Blueprint

Este proyecto incluye `render.yaml`, `.python-version` y `Procfile`. Para publicarlo: 

1. Crea un repositorio nuevo en GitHub llamado `sismoanalisis-chile` (público si utilizas el plan Free de GitHub Pages/Render para código abierto).
2. Sube el contenido completo de esta carpeta a la raíz del repositorio. No incluyas `.venv` ni `__pycache__`.
3. En Render, selecciona **New → Blueprint** y conecta ese repositorio.
4. Render leerá `render.yaml`; selecciona el plan Free y confirma la creación del servicio.
5. Cuando el despliegue termine, abre la URL `https://<nombre-del-servicio>.onrender.com`.
6. Verifica `/api/health`: debe mostrar el estado real de los tres servicios FDSN del CSN.

También puedes crear un **Web Service** manual con estos valores:

- Runtime: `Python 3`
- Build command: `pip install -r requirements.txt`
- Start command: `uvicorn app:app --host 0.0.0.0 --port $PORT`
- Health check path: `/api/health`

Render ejecuta Python en su infraestructura remota; no en el PC del usuario. El servidor gratuito se suspende tras 15 minutos sin tráfico y puede tardar alrededor de un minuto en despertar al recibir una nueva visita. El sistema Free es adecuado para pruebas, no para operación crítica.

## Modo Monitor v0.4 (sin servicios de pago)

El Modo Monitor funciona mientras el usuario mantiene abierta la página. El navegador solicita un ciclo, espera a que termine y recién entonces programa el siguiente para evitar llamadas simultáneas. Valores iniciales: ventana de 120 s, retardo de datos de 20 s y intervalo objetivo seleccionable de 60/90/120 s (sin solapar ciclos; si un ciclo tarda más que el intervalo, el siguiente comienza al terminar el anterior). Se requieren al menos 4 estaciones y se admiten hasta 6 por ciclo para mantener acotados el tráfico de salida y el uso del servidor gratuito. El backend limita la concurrencia a cuatro descargas.

- Selecciona entre 4 y 6 estaciones con componente vertical Z y horizontal N/E/1/2, procurando una distribución geográfica adecuada.
- Inicia el monitor. Mantén la pestaña abierta y el equipo activo.
- Los picks STA/LTA + AIC se deduplican en memoria durante la sesión.
- La inversión automática es experimental y se marca como preliminar o de calidad insuficiente. No es confirmación de un sismo.
- El historial y los picks pueden exportarse en JSON desde la interfaz. No existe persistencia de servidor entre reinicios o sesiones.
- Render Free puede suspender el servicio si no recibe tráfico; la primera consulta puede tardar al despertar. El monitoreo no funciona con la pestaña cerrada ni como proceso 24/7.

## Limitaciones científicas actuales

- No calcula ML, mb, Ms ni Mw. La estimación ML requiere simulación Wood-Anderson y calibración/atenuación validada para Chile.
- No hay conexión SeedLink continua; el monitor consulta ventanas FDSN DataSelect periódicas mientras la sesión del navegador permanece abierta.
- IASP91 y AK135 son modelos globales, no un modelo regional de corteza/subducción chilena.
- La inversión es experimental y no sustituye una localización oficial del CSN.
- La ruta manual `/api/locate` exige picks confirmados. El endpoint de monitorización puede intentar una inversión experimental con picks automáticos no confirmados, pero la etiqueta siempre advierte que requieren revisión.
- La aplicación no es un sistema de alerta temprana.

## Endpoints principales

- `GET /api/health` — estado del backend y conectividad FDSN.
- `GET /api/stations` — inventario de estaciones/canales.
- `POST /api/analyze` — descarga y procesamiento de formas de onda.
- `POST /api/locate` — localización usando picks confirmados.
- `POST /api/monitor/cycle` — ejecuta un ciclo de monitorización (llamado por el navegador).
- `POST /api/monitor/locate` — intenta una localización preliminar a partir de picks automáticos no revisados.

## Fuentes

- CSN WebRTTV: https://owl.csn.uchile.cl/webrttv-station/
- FDSN Station: https://eew.csn.uchile.cl/fdsnws/station/1/
- FDSN DataSelect: https://eew.csn.uchile.cl/fdsnws/dataselect/1/
- FDSN Availability: https://eew.csn.uchile.cl/fdsnws/availability/1/
- Metodología de magnitudes CSN: https://www.csn.uchile.cl/formulas-para-estimar-la-magnitud/

## Uso de recursos y persistencia

El backend no conserva archivos cargados entre reinicios. Las selecciones, picks y resultados del monitor permanecen en memoria del navegador durante la sesión y se pueden exportar a JSON. La aplicación no requiere base de datos para el flujo de análisis actual.
