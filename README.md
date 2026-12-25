# RotoRenderQueue

## Español

Cola para Linux que recorta una carpeta entera de vídeos con
[Sammie-Roto-2](https://github.com/Zarxrax/Sammie-Roto-2), sin abrir su interfaz. Se
indica qué recortar con un texto, como `person`, y la cola busca, sigue y extrae el
matte de cada plano. No hace falta marcar puntos antes.

Requisitos:

- Linux con Python 3.10+.
- Un Sammie-Roto-2 con `sammie/headless.py` y la búsqueda por texto instalada (el
  instalador pregunta por ella). Los modelos que falten se descargan la primera vez.
- Las dependencias de este paquete.

```bash
./scripts/dependencies.sh --install
cp config.example.yaml config.yaml   # y cambiar las rutas
```

### Uso

```bash
# 1. Ver qué se va a recortar, a unos segundos por plano
./.venv/bin/python roto_render_queue/main.py --config config.yaml --preview

# 2. Renderizar
./.venv/bin/python roto_render_queue/main.py --config config.yaml
```

El primer paso crea `vista_previa/index.html` en la carpeta de salidas, con una imagen
de la selección de cada plano y los dudosos al principio.

### Qué entra

- Vídeos `.mov .mp4 .m4v .mkv .avi .webm`: selección por texto con `seleccion` y
  `ajustes`, que `excepciones` puede cambiar para algunos planos.
- Proyectos `.sammie`: usan sus puntos y sus ajustes guardados. Si no tienen puntos, se
  busca el texto. Solo cambian sus ajustes una excepción o `--modelo`.
- Si un vídeo tiene al lado un `.sammie` con el mismo nombre, manda el proyecto.

### Planos por revisar

Si no aparece nada, o hay un número de objetos distinto de `esperados`, el plano queda
como `review`: no se renderiza y la cola sigue. Para resolverlo, añada una excepción, o
abra el vídeo en Sammie, marque los puntos y guarde el proyecto junto al vídeo con el
mismo nombre. Después vuelva a lanzar la cola.

Límites de la selección por texto:

- Se busca en cinco frames repartidos por el plano, pero se selecciona en uno solo: el
  primero, salvo que en otro la detección sea bastante más segura. Si alguien entra
  después, la vista previa y el informe avisan de que cambia el número de objetos.
- Cada vídeo debe ser un solo plano. Si tiene cortes, el matte falla alrededor de ellos.
- Encuentra personas y cosas enteras. Con una prenda (`red shirt`) recorta a la persona.

### Qué sale

Cada plano tiene su carpeta, `<salidas>/<ruta del plano sin extensión>/`, con un
`reporte.txt` y una subcarpeta por cada opción de `salidas`:

- `juntos`: `combined/`, PNG RGB `uint8` sin alfa con todos los objetos.
- `separados`: `object_0/`, `object_1/`…, lo mismo para cada objeto.
- `exr`: `exr/`, EXR de 16 bits con todos los objetos en RGB y una capa por objeto
  (`Object_0.Y`…). El matte de Sammie es de 8 bits, así que no tiene más precisión que el
  PNG: la ventaja es tener todo en un archivo por frame.

Los frames van de `0000` en adelante. En la carpeta de salidas quedan también
`resumen_cola.md` y `resumen_cola.json`.

La cola nunca sobrescribe una salida. Un plano terminado se omite tras validar otra vez
sus archivos. Si cambian su entrada, su selección o sus ajustes, hay que mover o borrar
su carpeta para renderizarlo de nuevo. Ctrl+C detiene la cola de forma ordenada, y al
relanzarla continúa por donde iba.

Códigos de salida: `0` todo bien, `1` algún fallo, `2` configuración no válida, `3` hay
planos por revisar, `130` interrumpida.

### Desde la versión con Samosa

Samosa ya no se usa. Parta de `config.example.yaml`: `ruta_sammie` sustituye a
`servidor_samosa`, y `ajustes.matany_model` a `modelo_matting`. Mueva a otro sitio el
`estado_cola.json` anterior. Cada plano tiene ahora su propia carpeta de salida: antes,
`toma/plano.sammie` salía en `toma/`, y ahora sale en `toma/plano/`.

### Tests sin GPU

```bash
./.venv/bin/python -m unittest -v
```

Usan un Sammie simulado. El contrato entre los dos programas está en
[API_NOTES.md](API_NOTES.md).

## English

A Linux queue that mattes a whole folder of videos with
[Sammie-Roto-2](https://github.com/Zarxrax/Sammie-Roto-2), without its interface. Say what
to select with a text such as `person`; no points have to be saved first.

It needs Python 3.10+, a Sammie-Roto-2 that has `sammie/headless.py` with text search
installed, and this package's dependencies (`scripts/dependencies.sh --install`). Copy
`config.example.yaml` to `config.yaml` and set the paths.

Run `roto_render_queue/main.py --config config.yaml --preview` to get a page that shows
the selection of every clip in seconds, and the same command without `--preview` to render.

- **Input:** videos, selected by text, and `.sammie` projects, which keep their saved
  points and settings. A project replaces the video of the same name next to it.
- **Review:** if nothing is found, or not the expected number of objects, the clip is
  marked `review` and is not rendered. Add an exception for it, or save a project with
  points next to the video.
- **Output:** one folder per clip with `reporte.txt` and, as chosen in `salidas`, PNG
  mattes with all objects together (`combined/`), PNG mattes for each object
  (`object_0/`…), and 16-bit float EXR with a layer for each object (`exr/`). Existing
  output is never overwritten, and finished clips are validated and skipped.
- **Exit codes:** `0` done, `1` failures, `2` invalid configuration, `3` clips to review,
  `130` interrupted.

Samosa is no longer used; old configuration and state files are rejected with guidance.
Tests need no GPU: `python -m unittest -v`.
