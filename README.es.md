# RotoRenderQueue

[English](README.md) | **Español**

Cola para Linux que recorta una carpeta entera de planos con
[Sammie-Roto-2](https://github.com/Zarxrax/Sammie-Roto-2). Hay tres formas de indicar qué
recortar, y se pueden combinar:

- **Por texto**: se escribe `person`, por ejemplo, y la cola lo busca en cada vídeo. No hace
  falta marcar puntos antes.
- **Proyectos guardados**: se preparan los planos en Sammie, se guardan como proyectos
  `.sammie` y la cola renderiza la carpeta entera.
- **A mano**: cuando el texto no funciona en un plano, la cola abre Sammie para
  seleccionarlo, un plano tras otro, y los renderiza todos después.

![Un frame de un plano y, al lado, el matte del conejo](docs/example.jpg)

Un frame y su matte, hecho por la cola con el texto `rabbit`, `objects: largest` y `grow: 0`.
Imagen: [Big Buck Bunny](https://peach.blender.org/), © 2008 Blender Foundation, [CC BY 3.0](https://creativecommons.org/licenses/by/3.0/); se añadió el matte.

Requisitos:

- Linux con Python 3.10+.
- [Este Sammie-Roto-2](https://github.com/c4p0/Sammie-Roto-2/tree/render-queue), la rama
  `render-queue` de un fork. El original no tiene `sammie/headless.py` ni
  `sammie/select_points.py`, que la cola necesita. Para seleccionar por texto, responda que sí a la
  búsqueda por texto en su instalador. Los modelos que falten se descargan la primera vez.
- Las dependencias de este paquete.

```bash
git clone -b render-queue https://github.com/c4p0/Sammie-Roto-2.git
bash Sammie-Roto-2/install.sh

git clone https://github.com/c4p0/RotoRenderQueue.git
cd RotoRenderQueue
./scripts/dependencies.sh --install
cp config.example.es.yaml config.yaml   # y cambiar las rutas
```

Las claves principales de `config.yaml` (`config.example.es.yaml` las explica todas):

| Clave | Significado |
| --- | --- |
| `language` | Idioma de los mensajes, informes y vista previa: `en` o `es` |
| `mode` | Qué entradas usar: `mixed`, `projects` o `auto` |
| `input_dir` | Carpeta con los vídeos y proyectos |
| `output_dir` | Carpeta de salidas |
| `sammie_path` | Carpeta de Sammie-Roto-2 |
| `outputs` | `combined`, `separate`, `exr`: una o varias |
| `selection` | Qué recortar: `text`, `objects`, número esperado (`expected`) y puntuación mínima (`threshold`) |
| `settings` | Ajustes de Sammie |
| `exceptions` | Otra selección u otros ajustes para algunos planos |
| `exclude` | Archivos que se dejan fuera |

Para refinar los bordes de los mattes, añada `matany_refine: true` a `settings`. Funciona con
`matany_model: MatAnyone2` o `MatAnyone-E`; los demás modelos lo ignoran. Necesita la misma instalación
opcional de Sammie que la búsqueda por texto, y una copia de `render-queue` del 30 de diciembre de 2026 o
posterior: las anteriores rechazan el ajuste. Ayuda sobre todo con vídeo 1080p, y el matting tarda varias
veces más. Más información, en inglés, en
[Refine edges](https://github.com/c4p0/Sammie-Roto-2/tree/render-queue#refine-edges-optional).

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

Otras opciones:

| Opción | Qué hace |
| --- | --- |
| `--select` | Selecciona por texto y abre Sammie con los planos por revisar |
| `--select "plano_03*"` | Abre los planos que coincidan, aunque su selección parezca buena |
| `--select --render` | Lo mismo, y después lo renderiza todo |
| `--only "escena_03/*"` | Usa solo los planos que coincidan |
| `--redo "plano_03*"` | Repite planos terminados. La salida anterior pasa a `replaced/` |
| `--redo-changed` | Lo mismo, pero solo con los planos terminados cuyo archivo de entrada cambió |
| `--watch` | No termina: espera planos nuevos y los renderiza, hasta que se detiene |
| `--status` | Solo escribe el estado de la cola en JSON, también mientras funciona |
| `--model MatAnyone2` | Usa otro modelo de matting en todos los planos |

Los patrones se comparan con la ruta del plano dentro de la carpeta de entrada, con su
extensión. Escríbalos entre comillas. Para volver a seleccionar un plano ya renderizado:
`--select "plano_03*" --render --redo "plano_03*"`.

Los planos que se añadan a la carpeta de entrada, o se reemplacen, mientras la cola renderiza se
procesan al final de la misma ejecución.

### Desde Sammie

El menú **Queue** de [este Sammie-Roto-2](https://github.com/c4p0/Sammie-Roto-2/tree/render-queue)
añade el proyecto abierto a la carpeta de entrada, inicia la cola, muestra cómo va cada plano y la
detiene. La primera vez pide la carpeta de RotoRenderQueue y el `config.yaml`, cuyo `mode` debe ser
`projects` o `mixed`. La cola sigue aunque se cierre Sammie. Se inicia con `--redo-changed`, así que
un proyecto terminado que se añade otra vez se renderiza de nuevo, y su salida anterior pasa a
`replaced/`.

![La ventana Render Queue con cuatro planos: uno terminado, uno por revisar, uno renderizando y uno en espera](docs/queue-status.png)

**Queue > Queue Status** mientras la cola renderiza. La interfaz de Sammie está en inglés.

## Varios equipos

Con una carpeta compartida (NFS, SMB o cualquier otra), las estaciones solo preparan los planos y
otras máquinas los renderizan. La misma carpeta sirve para un solo equipo, para varias estaciones con
una máquina de render y para varias máquinas que se reparten el trabajo.

No hay ningún servicio de red: todo se hace con archivos en esa carpeta. Quien pueda escribir en ella
puede cambiar la cola, así que dé acceso solo a su equipo de trabajo.

Cada estación y cada máquina de render debe poder leer y escribir lo que las demás crean ahí. Si usan
usuarios distintos, póngalos en el mismo grupo, asígnele la carpeta con `chmod 2775` y use
`umask 002`; o monte la carpeta con el mismo usuario en todas. Un trabajo que una máquina no puede usar
se omite, con un mensaje en su log, y los demás siguen.

### Máquina de render

Necesita Linux, este repositorio y [el mismo Sammie-Roto-2](https://github.com/c4p0/Sammie-Roto-2/tree/render-queue).

```bash
cp worker.example.es.yaml worker.yaml   # después cambie las rutas
./.venv/bin/python roto_render_queue/worker.py --config worker.yaml --create   # solo una vez, con la carpeta vacía
./.venv/bin/python roto_render_queue/worker.py --config worker.yaml
```

Espera trabajos hasta que se detiene; con `--once` termina cuando no quedan. Para que arranque con el
equipo, use [scripts/roto-render-worker.service](scripts/roto-render-worker.service).

| Clave | Significado |
| --- | --- |
| `jobs_dir` | La carpeta compartida, con la ruta que tiene en esta máquina |
| `work_dir` | Carpeta local para los temporales. Una distinta por cada programa que renderiza |
| `name` | Nombre que muestra Sammie |
| `models`, `max_resolution` | Lo que puede renderizar esta máquina. El resto queda para otras |
| `output_dir` | Dónde van los mattes. Por defecto, junto a cada trabajo en la carpeta compartida |

Para añadir máquinas, repita lo mismo en cada una con la misma carpeta compartida, sin `--create`.

### Estaciones

En [este Sammie-Roto-2](https://github.com/c4p0/Sammie-Roto-2/tree/render-queue), elija **Queue >
Queue Settings > Send to the render machines of a shared folder**. Ahí no hace falta RotoRenderQueue.

- **Add to Queue** copia el proyecto a la carpeta compartida. Dos planos con el mismo nombre no se pisan.
- **Queue Status** muestra los planos de todos y las máquinas, y permite cancelar, repetir, dar
  prioridad, borrar y pausar.

### Qué pasa si algo falla

- **Se detiene una máquina** de forma ordenada: su plano vuelve a la cola en el momento.
- **Una máquina se cae**: tras 3 minutos sin noticias, otra que esté libre empieza el plano de nuevo.
  Si es la única, lo hace al volver. Un plano que queda a medias 3 veces se marca como fallido.
- **Falla la red**: la máquina sigue renderizando y entrega el resultado cuando vuelve. Si otra tomó
  el plano mientras tanto, solo se conserva un resultado.
- **Los relojes de los equipos no coinciden**: no importa.

Los trabajos terminados siguen en la carpeta compartida, con sus proyectos, hasta que alguien los borra.

## Qué entra

`mode` elige qué se usa de la carpeta de entrada:

- `mixed` (por defecto): vídeos y proyectos `.sammie`.
- `projects`: solo proyectos `.sammie`, con los puntos y ajustes que tienen guardados. No hacen
  falta `selection` ni `settings`. Un proyecto sin puntos queda por revisar.
- `auto`: solo vídeos, seleccionados por texto.

Sobre cada tipo de archivo:

- Vídeos `.mov .mp4 .m4v .mkv .avi .webm`: selección por texto con `selection` y
  `settings`, que `exceptions` puede cambiar para algunos planos.
- Proyectos `.sammie`: usan sus puntos y sus ajustes guardados. Si no tienen puntos, se
  busca el texto, salvo en el modo `projects`. Solo cambian sus ajustes una excepción o `--model`.
- Las carpetas ocultas y las papeleras no se miran. Las carpetas enlazadas no se siguen, y el log lo avisa.
- Un archivo que no se puede usar, porque es un enlace, no se puede leer o su nombre no es UTF-8, queda
  como fallido, y los demás se renderizan.
- En el modo `mixed`, si un vídeo tiene al lado un `.sammie` con el mismo nombre, manda el proyecto.

## Planos por revisar

Si no aparece nada, o hay un número de objetos distinto de `expected`, el plano queda
como `review`: no se renderiza y la cola sigue. Hay varias formas de resolverlo:

- Seleccionarlo a mano con `--select`.
- Dar varios textos, como en `text: ["person", "dancer"]`: cada uno se prueba solo si los
  anteriores no dieron un resultado claro.
- Añadir una excepción con otro texto, o sin `expected`.

Después vuelva a lanzar la cola.

### Selección a mano

`--select` hace primero la selección automática de los planos sin renderizar. Después abre
Sammie con cada uno de los dudosos, con lo que se haya encontrado ya marcado. Corrija los
puntos y use los botones de arriba:

- **Guardar y seguir**: conserva los puntos y pasa al plano siguiente.
- **Omitir**: deja el plano por revisar.
- **Terminar**: cierra la ventana. Lo guardado se conserva, y `--select` continúa con el resto.

Solo se guardan los puntos, en `selections/` dentro de la carpeta de salidas: la carpeta de
entrada no cambia, y el plano se renderiza con los ajustes de la cola, no con los que se muevan
en la ventana. Para volver a la selección automática, borre ahí el archivo del plano. Si el
vídeo cambia, hay que seleccionarlo otra vez.

La ventana usa su propia sesión, así que no toca la que haya abierta en Sammie. Necesita un
escritorio: por SSH, `--select` solo da un error.

### Límites de la selección por texto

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

La cola nunca sobrescribe una salida. Un plano terminado se omite si sus archivos son los mismos, por
su tamaño y fecha, y si no, se validan otra vez. Dos colas no pueden usar a la vez la misma carpeta de
salidas. Si cambian su entrada, su selección o sus ajustes, use `--redo` para
renderizarlo de nuevo. Ctrl+C detiene la cola de forma ordenada, y al
relanzarla continúa por donde iba.

Los logs se rotan a los 10 MB, y se conservan los tres últimos.

Códigos de salida: `0` todo bien, `1` algún fallo, `2` configuración no válida, `3` hay
planos por revisar, `130` interrumpida.

Si un plano se queda sin memoria de GPU porque la usan otros programas, la cola espera hasta
`gpu_wait` segundos (1800 por defecto) a que se libere y lo intenta otra vez. Si el plano no cabe
ni con la GPU para él solo, falla sin esperar.

## Cuándo renderiza

Por defecto, cada plano empieza en cuanto termina el anterior. Con estas claves, de `config.yaml` o
`worker.yaml`, puede esperar:

| Clave | Significado |
| --- | --- |
| `only_when_idle: 15` | Solo tras 15 minutos sin teclado ni ratón, para un equipo en el que también se trabaja |
| `render_hours: "20:00-07:00"` | Solo a esas horas del equipo |
| `min_free_gb: 2` | Solo con ese espacio libre en los discos donde escribe. Por defecto, 2 |

El plano que se está renderizando siempre termina, aunque alguien vuelva o acabe el horario: detenerlo
perdería lo hecho. `--status` y las ventanas de Sammie dicen por qué espera la cola.

`only_when_idle` necesita una sesión X11. Con Wayland, o si la sesión no se puede leer, el log avisa y la
cola renderiza sin tenerlo en cuenta. El servicio de una máquina de render puede necesitar esto una vez,
dentro de la sesión de escritorio: `systemctl --user import-environment DISPLAY XAUTHORITY`, y después
volver a iniciarlo.

### Si el equipo tiene un problema

Antes de cada plano, la cola comprueba el espacio libre y, con una tarjeta NVIDIA, que la GPU funcione. Si
no, Sammie seguiría con el procesador, que tarda horas. Si un plano falla, comprueba también que Sammie
arranque. Cuando el problema es del equipo y no del plano, el plano no se marca como fallido:

- **La cola de un solo equipo** se detiene con el motivo, y los planos esperan a la próxima ejecución. Con
  `--watch`, vuelve a mirar cada minuto y sigue cuando se resuelve.
- **Una máquina de render** devuelve su plano y no toma más hasta que se resuelva, así que los renderizan
  las demás.

Si el equipo falla 3 veces con el mismo plano, ese plano se marca como fallido.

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
