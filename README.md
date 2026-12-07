# SismoAnálisis Chile — Web App v0.3

Aplicación web alojada para analizar formas de onda reales de la Red Sismológica Nacional mediante los servicios FDSN del CSN. El usuario final solo necesita un navegador: **no debe instalar Python, ObsPy ni ningún programa en su computador**. Python, ObsPy y SciPy se ejecutan únicamente en el servidor remoto.

## Funciones

- Consulta de estaciones/canales del CSN mediante FDSN Station.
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

## Limitaciones científicas actuales

- No calcula ML, mb, Ms ni Mw. La estimación ML requiere simulación Wood-Anderson y calibración/atenuación validada para Chile.
- No hay aún conexión continua SeedLink; la descarga es por ventanas FDSN.
- IASP91 y AK135 son modelos globales, no un modelo regional de corteza/subducción chilena.
- La inversión es experimental y no sustituye una localización oficial del CSN.
- Los picks automáticos son candidatos. Solo los confirmados manualmente ingresan a la inversión.
- La aplicación no es un sistema de alerta temprana.

## Endpoints principales

- `GET /api/health` — estado del backend y conectividad FDSN.
- `GET /api/stations` — inventario de estaciones/canales.
- `POST /api/analyze` — descarga y procesamiento de formas de onda.
- `POST /api/locate` — localización usando picks confirmados.

## Fuentes

- CSN WebRTTV: https://owl.csn.uchile.cl/webrttv-station/
- FDSN Station: https://eew.csn.uchile.cl/fdsnws/station/1/
- FDSN DataSelect: https://eew.csn.uchile.cl/fdsnws/dataselect/1/
- FDSN Availability: https://eew.csn.uchile.cl/fdsnws/availability/1/
- Metodología de magnitudes CSN: https://www.csn.uchile.cl/formulas-para-estimar-la-magnitud/

## Uso de recursos y persistencia

El backend no conserva archivos cargados entre reinicios. La selección, picks y resultados permanecen en el navegador durante la sesión y se pueden exportar a JSON. La aplicación no requiere base de datos para el flujo de análisis actual.
