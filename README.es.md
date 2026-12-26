# RotoRenderQueue

[English](README.md) | **Español**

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
cp config.example.es.yaml config.yaml   # y cambiar las rutas
```

Las claves principales de `config.yaml` (`config.example.es.yaml` las explica todas):

| Clave | Significado |
| --- | --- |
| `language` | Idioma de los mensajes, informes y vista previa: `en` o `es` |
| `input_dir` | Carpeta con los vídeos y proyectos |
| `output_dir` | Carpeta de salidas |
| `sammie_path` | Carpeta de Sammie-Roto-2 |
| `outputs` | `combined`, `separate`, `exr`: una o varias |
| `selection` | Qué recortar: `text`, `objects`, número esperado (`expected`) y puntuación mínima (`threshold`) |
| `settings` | Ajustes de Sammie |
| `exceptions` | Otra selección u otros ajustes para algunos planos |
| `exclude` | Archivos que se dejan fuera |

Los motivos y avisos que da Sammie están siempre en inglés.

## Uso

```bash
# 1. Ver qué se va a recortar, a unos segundos por plano
./.venv/bin/python roto_render_queue/main.py --config config.yaml --preview

# 2. Renderizar
./.venv/bin/python roto_render_queue/main.py --config config.yaml
```

El primer paso crea `preview/index.html` en la carpeta de salidas, con una imagen
de la selección de cada plano y los dudosos al principio.

## Qué entra

- Vídeos `.mov .mp4 .m4v .mkv .avi .webm`: selección por texto con `selection` y
  `settings`, que `exceptions` puede cambiar para algunos planos.
- Proyectos `.sammie`: usan sus puntos y sus ajustes guardados. Si no tienen puntos, se
  busca el texto. Solo cambian sus ajustes una excepción o `--model`.
- Si un vídeo tiene al lado un `.sammie` con el mismo nombre, manda el proyecto.

## Planos por revisar

Si no aparece nada, o hay un número de objetos distinto de `expected`, el plano queda
como `review`: no se renderiza y la cola sigue. Para resolverlo, añada una excepción, o
abra el vídeo en Sammie, marque los puntos y guarde el proyecto junto al vídeo con el
mismo nombre. Después vuelva a lanzar la cola.

Límites de la selección por texto:

- Se busca en cinco frames repartidos por el plano, pero se selecciona en uno solo: el
  primero, salvo que en otro la detección sea bastante más segura. Si alguien entra
  después, la vista previa y el informe avisan de que cambia el número de objetos.
- Cada vídeo debe ser un solo plano. Si tiene cortes, el matte falla alrededor de ellos.
- Encuentra personas y cosas enteras. Con una prenda (`red shirt`) recorta a la persona.

## Qué sale

Cada plano tiene su carpeta, `<salidas>/<ruta del plano sin extensión>/`, con un
`report.txt` y una subcarpeta por cada opción de `outputs`:

- `combined`: `combined/`, PNG RGB `uint8` sin alfa con todos los objetos.
- `separate`: `object_0/`, `object_1/`…, lo mismo para cada objeto.
- `exr`: `exr/`, EXR de 16 bits con todos los objetos en RGB y una capa por objeto
  (`Object_0.Y`…). El matte de Sammie es de 8 bits, así que no tiene más precisión que el
  PNG: la ventaja es tener todo en un archivo por frame.

Los frames van de `0000` en adelante. En la carpeta de salidas quedan también
`queue_summary.md` y `queue_summary.json`.

La cola nunca sobrescribe una salida. Un plano terminado se omite tras validar otra vez
sus archivos. Si cambian su entrada, su selección o sus ajustes, hay que mover o borrar
su carpeta para renderizarlo de nuevo. Ctrl+C detiene la cola de forma ordenada, y al
relanzarla continúa por donde iba.

Códigos de salida: `0` todo bien, `1` algún fallo, `2` configuración no válida, `3` hay
planos por revisar, `130` interrumpida.

## Desde una versión anterior

Las configuraciones con los primeros nombres de las claves, en español (`directorio_base`,
`seleccion`…), siguen funcionando, y muestran los mensajes en español si `language` no dice
otra cosa. Los planos terminados siguen siendo válidos. Algunos archivos cambian de nombre:
`report.txt`, `queue_summary.*` y `preview/` eran `reporte.txt`, `resumen_cola.*` y
`vista_previa/`.

Para pasar una configuración a los nombres nuevos, conserve el mismo archivo de estado: por
ejemplo, `state_file: "estado_cola.json"`.

Desde la versión con Samosa, que ya no se usa, parta de `config.example.es.yaml`:
`sammie_path` sustituye a `servidor_samosa`, y `settings.matany_model` a `modelo_matting`.
Mueva a otro sitio el `estado_cola.json` anterior. Cada plano tiene ahora su propia carpeta de salida: antes,
`toma/plano.sammie` salía en `toma/`, y ahora sale en `toma/plano/`.

## Tests sin GPU

```bash
./.venv/bin/python -m unittest -v
```

Usan un Sammie simulado. El contrato entre los dos programas está en
[API_NOTES.es.md](API_NOTES.es.md).
