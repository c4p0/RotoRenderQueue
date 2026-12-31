"""Messages of the queue. The code has them in English; this is their Spanish version."""

SPANISH = {
    "{name} must be a YAML mapping": "{name} debe ser un objeto YAML",
    "not allowed: ": "no admitidas: ",
    "Invalid keys in {name} ({problems})": "Claves inválidas en {name} ({problems})",
    "{key} must be a non-empty text": "{key} debe ser texto no vacío",
    "{key} must be a number": "{key} debe ser numérico",
    "{key} must be finite": "{key} debe ser finito",
    "zero or more": "no negativo",
    "more than zero": "mayor que cero",
    "{key} must be {qualifier}": "{key} debe ser {qualifier}",
    "{key} must be an integer": "{key} debe ser entero",
    "{key} must be an absolute path": "{key} debe ser una ruta absoluta",
    "{name}.objects must be all, largest or a number from 1":
        "{name}.objects debe ser all, largest o un número desde 1",
    "{name}.threshold must be less than 1": "{name}.threshold debe ser menor que 1",
    "{name} must be a list of texts": "{name} debe ser una lista de textos",
    "There is no executable interpreter in {folder}/.venv/bin/python":
        "No hay un intérprete ejecutable en {folder}/.venv/bin/python",
    "The configuration {path} cannot be read: {error}": "No se puede leer la configuración {path}: {error}",
    "Invalid YAML in {path}: {error}": "YAML inválido en {path}: {error}",
    "The configuration is from the Samosa version. The queue now uses Sammie directly: start from config.example.yaml, with sammie_path instead of servidor_samosa and settings.matany_model instead of modelo_matting":
        "La configuración es de la versión con Samosa. Ahora la cola usa Sammie directamente: parta de config.example.yaml, con sammie_path en lugar de servidor_samosa y settings.matany_model en lugar de modelo_matting",
    "input_dir does not exist or is not a folder: {path}": "input_dir no existe o no es directorio: {path}",
    "input_dir and output_dir cannot overlap": "input_dir y output_dir no pueden solaparse",
    "sammie_path does not contain a Sammie-Roto-2 with sammie/headless.py: {path}":
        "sammie_path no contiene un Sammie-Roto-2 con sammie/headless.py: {path}",
    "matting model not allowed: {model}": "modelo de matting no admitido: {model}",
    "exceptions must be a list": "exceptions debe ser una lista",
    "selection.text is required": "selection.text es obligatorio",
    "outputs must have one or more of: {names}": "outputs debe tener una o más de: {names}",
    "state_file and log_file must be different": "state_file y log_file deben ser distintos",
    "Symlink inputs are not allowed: {path}": "No se admiten entradas symlink: {path}",
    "Name reserved for the queue, rename the input: {clip}":
        "Nombre reservado para la cola, renombre la entrada: {clip}",
    "Two inputs would produce the same output {path}: {first}, {second}":
        "Dos entradas producirían la misma salida {path}: {first}, {second}",
    "The output of {clip} would be inside the output of {parent}; rename the folder or the video":
        "La salida de {clip} quedaría dentro de la de {parent}; renombre la carpeta o el vídeo",
    "Interrupted while calculating the SHA-256 of {path}": "Interrumpido calculando SHA-256 de {path}",
    "The state {path} cannot be read: {error}": "No se puede leer el estado {path}: {error}",
    "The v{version} state {path} is from the Samosa version; move that file somewhere else and run again":
        "El estado v{version} {path} es de la versión con Samosa; mueva ese archivo a otro sitio y vuelva a ejecutar",
    "State version {version!r} is not supported in {path}; {required} is required":
        "Versión de estado {version!r} no admitida en {path}; se requiere {required}",
    "Invalid projects in {path}": "projects inválido en {path}",
    "The previous run was interrupted before it finished":
        "Ejecución anterior interrumpida antes de completar",
    "Invalid internal projects state": "Estado interno projects inválido",
    "Invalid internal queue state": "Estado interno queue inválido",
    "Project missing from the state: {clip}": "Proyecto ausente del estado: {clip}",
    "Invalid record: {clip}": "Registro inválido: {clip}",
    "Invalid number of attempts: {clip}": "Número de intentos inválido: {clip}",
    "The queue lock {path} cannot be opened: {error}": "No se puede abrir el lock de cola {path}: {error}",
    "The lock must be a regular file without hardlinks: {path}":
        "El lock debe ser un archivo regular sin hardlinks: {path}",
    "Another instance holds the lock {path}": "Otra instancia posee el lock {path}",
    "The queue lock {path} cannot be written: {error}":
        "No se puede escribir el lock de cola {path}: {error}",
    "Sammie cannot be run in {path}: {error}": "Sammie no se puede ejecutar en {path}: {error}",
    "Sammie could not be started: {error}": "No se pudo iniciar Sammie: {error}",
    "Sammie ended before receiving the job: {error}": "Sammie terminó antes de recibir el trabajo: {error}",
    "Interrupted while processing {path}": "Interrumpido procesando {path}",
    "Sammie has made no progress for {seconds:g}s; stopping it":
        "Sammie lleva {seconds:g}s sin progreso; se detiene",
    "Sammie ended without a result, with code {code}; see {path}":
        "Sammie terminó sin resultado con código {code}; consulte {path}",
    "Invalid message from Sammie: {line!r}": "Mensaje de Sammie no válido: {line!r}",
    "Stopping Sammie pid=%s with %s": "Deteniendo Sammie pid=%s con %s",
    "Sammie is still alive after SIGKILL pid=%s": "Sammie sigue vivo después de SIGKILL pid=%s",
    "expected_frames must be more than zero": "expected_frames debe ser mayor que cero",
    "The expected dimensions must be more than zero": "Las dimensiones esperadas deben ser mayores que cero",
    "The {kind} output is not a regular folder: {path}":
        "La salida {kind} no es un directorio regular: {path}",
    "Interrupted while validating {path}": "Interrumpido validando {path}",
    "Irregular item in the output: {path}": "Elemento no regular en salida: {path}",
    "Unexpected file in the {kind} output: {path}": "Archivo inesperado en salida {kind}: {path}",
    "{kind} name without a frame number: {name}": "Nombre {kind} sin número de frame: {name}",
    "Duplicate {kind} frame: {frame}": "Frame {kind} duplicado: {frame}",
    "Empty {kind}: {path}": "{kind} vacío: {path}",
    "Unreadable {kind}: {path}": "{kind} ilegible: {path}",
    "{kind} must be {dtype}: {path}": "{kind} debe ser {dtype}: {path}",
    "{kind} must have exactly three RGB channels and no alpha: {path}":
        "{kind} debe contener exactamente tres canales RGB sin alfa: {path}",
    "{kind} without a usable image: {path}": "{kind} sin imagen útil: {path}",
    "{kind} is not a grayscale RGB matte: {path}": "{kind} no es un matte RGB en escala de grises: {path}",
    "EXR with values outside 0 to 1: {path}": "EXR con valores fuera de 0 a 1: {path}",
    "Inconsistent {kind} dimensions: {path}": "Dimensiones {kind} inconsistentes: {path}",
    "The {kind} sequence has no data": "La secuencia {kind} no contiene datos",
    "Incomplete {kind} sequence: expected 0..{last}, found {found}":
        "Secuencia {kind} incompleta: esperados 0..{last}, encontrados {found}",
    "{kind} dimensions {width}x{height} are not the expected {expected_width}x{expected_height}":
        "Dimensiones {kind} {width}x{height} distintas de las esperadas {expected_width}x{expected_height}",
    "The output is not a regular folder: {path}": "La salida no es un directorio regular: {path}",
    "Unexpected output folders in {path}: expected {expected}, found {found}":
        "Carpetas de salida inesperadas en {path}: esperadas {expected}, encontradas {found}",
    "A regular, non-empty report.txt is missing in {path}":
        "Falta un report.txt regular y no vacío en {path}",
    "Interrupted while syncing {path}": "Interrumpido sincronizando {path}",
    "The final output already exists and will not be overwritten: {path}":
        "La salida final ya existe y no se sobrescribirá: {path}",
    "Interrupted before promoting {path}": "Interrumpido antes de promover {path}",
    "{source} could not be promoted to {destination}: {error}":
        "No se pudo promover {source} a {destination}: {error}",
    "Interrupted while copying {path}": "Interrumpido copiando {path}",
    "Irregular item during promotion: {path}": "Elemento no regular durante promoción: {path}",
    "Promotion to another filesystem failed, {destination}: {error}":
        "Falló la promoción a otro sistema de archivos, {destination}: {error}",
    "Interrupted during {activity}": "Interrumpido durante {activity}",
    "The queue summary could not be written state=%s; the original exception is kept":
        "No se pudo escribir el resumen de la cola estado=%s; se conserva la excepción original",
    "the configuration check": "la comprobación de la configuración",
    "Invalid configuration for {clip}: {reason}": "Configuración no válida para {clip}: {reason}",
    "Cleaning interrupted staging: %s": "Limpiando staging interrumpido: %s",
    "Attempt to clean outside staging: {path}": "Intento de limpieza fuera de staging: {path}",
    "The staging of attempt %s could not be cleaned: %s": "No se pudo limpiar staging de intento %s: %s",
    "There is already an output from another version or with other settings in {path}; use --redo to render it again":
        "Ya hay una salida de otra versión o con otros ajustes en {path}; use --redo para volver a renderizar",
    "Invalid final output, it will not be overwritten: {error}":
        "Salida final inválida y no se sobrescribirá: {error}",
    "Project=%s attempt=%d": "Proyecto=%s intento=%d",
    "the project start": "el inicio del proyecto",
    "{reason}. Image: {path}": "{reason}. Imagen: {path}",
    "Sammie did not return positive total_frames, width and height":
        "Sammie no devolvió total_frames, width y height positivos",
    "Sammie reported {written} frames, {expected} were expected":
        "Sammie reportó {written} frames, se esperaban {expected}",
    "The input changed during processing: {path}": "La entrada cambió durante el procesamiento: {path}",
    "the final confirmation": "la confirmación final",
    "Completed project=%s frames=%d bytes=%d output=%s":
        "Completado proyecto=%s frames=%d bytes=%d salida=%s",
    "Interrupted by a signal": "Interrumpido por señal",
    "One or more clips failed": "Uno o más planos fallaron",
    "There are clips to review": "Hay planos por revisar",
    "Queue summary state=%s frames=%d bytes=%d fps=%s wall_time=%.3fs file=%s":
        "Resumen de la cola estado=%s frames=%d bytes=%d fps=%s tiempo_pared=%.3fs archivo=%s",
    "the preview": "la vista previa",
    "Preview %d/%d: %s": "Vista previa %d/%d: %s",
    "Scan complete: %d clips": "Escaneo completado: %d planos",
    "No videos or .sammie projects were found": "No se encontraron vídeos ni proyectos .sammie",
    "Skipped, already validated project=%s": "Omitido proyecto ya validado=%s",
    "Still to review=%s: %s": "Sigue por revisar=%s: %s",
    "An existing output prevents processing=%s": "Salida existente impide procesar=%s",
    "To review=%s: %s": "Por revisar=%s: %s",
    "The GPU is in use by other programs. Waiting for %.1f GiB of free memory for %s":
        "Otros programas usan la GPU. Esperando %.1f GiB de memoria libre para %s",
    "The GPU did not have enough free memory in {seconds:g}s, because of other programs":
        "La GPU no tuvo suficiente memoria libre en {seconds:g}s, por el uso de otros programas",
    "Failed project=%s attempt=%d/%d: %s": "Falló el proyecto=%s intento=%d/%d: %s",
    "closing the queue": "el cierre de la cola",
    "Received signal %s; requesting a clean stop": "Recibida señal %s; solicitando parada ordenada",
    "Preview ready, %d clips to look at: %s": "Vista previa lista, %d planos por mirar: %s",
    "Summary discovered=%d completed=%d skipped=%d to_review=%d failed=%d":
        "Resumen descubiertos=%d completados=%d omitidos=%d por_revisar=%d fallidos=%d",
    "Queue interrupted: %s": "Cola interrumpida: %s",
    "Queue aborted: %s": "Cola abortada: %s",
    "missing: ": "faltan: ",
    "the export": "la exportación",
    "the report": "el informe",
    "the queue": "la cola",
    "{name}.{key} is repeated, with its old name and the new one":
        "{name}.{key} está repetida, con su nombre antiguo y el nuevo",
    "language must be one of: {names}": "language debe ser uno de: {names}",
    "object {id}": "objeto {id}",
    "none": "ninguno",
    "Sammie queue report": "Informe de la cola de Sammie",
    "Input: {path}": "Entrada: {path}",
    "Input SHA-256: {hash}": "SHA-256 de la entrada: {hash}",
    "Selected by saved points": "Selección por puntos guardados",
    "Selected by text: {text}": "Selección por texto: {text}",
    "Objects in frame {frame}: {objects}": "Objetos en el frame {frame}: {objects}",
    "Settings: {settings}": "Ajustes: {settings}",
    "Warnings: {warnings}": "Avisos: {warnings}",
    "Output type: {type}": "Tipo de salida: {type}",
    "Outputs: {outputs}": "Salidas: {outputs}",
    "Frames: {count}": "Frames: {count}",
    "Dimensions: {width}x{height}": "Dimensiones: {width}x{height}",
    "Total size in bytes: {bytes}": "Tamaño total en bytes: {bytes}",
    "Finished UTC: {time}": "Finalizado UTC: {time}",
    "Error": "Error",
    "Review": "Revisar",
    "OK": "Correcto",
    "With warnings": "Con avisos",
    "Saved points": "Puntos guardados",
    "Text: {text}": "Texto: {text}",
    "No image": "Sin imagen",
    "Queue preview": "Vista previa de la cola",
    "{clips} clips, {pending} to review or with errors, {warned} with warnings. Created {time}.":
        "{clips} planos, {pending} por revisar o con error, {warned} con avisos. Generada {time}.",
    "en": "es",
    "Render queue summary": "Resumen de la cola de render",
    "Final state: `{state}`": "Estado final: `{state}`",
    "Start UTC: `{time}`": "Inicio UTC: `{time}`",
    "End UTC: `{time}`": "Fin UTC: `{time}`",
    "Total wall time: `{time}`": "Tiempo total de pared: `{time}`",
    "Accumulated processing time: `{time}`": "Tiempo acumulado de procesamiento: `{time}`",
    "Projects: {found} discovered, {completed} completed, {skipped} skipped, {recovered} recovered, {review} to review, {failed} failed, {interrupted} interrupted":
        "Proyectos: {found} descubiertos, {completed} completados, {skipped} omitidos, {recovered} recuperados, {review} por revisar, {failed} fallidos, {interrupted} interrumpidos",
    "Frames in this run: {processed} processed, {reused} reused":
        "Frames en esta ejecución: {processed} procesados, {reused} reutilizados",
    "Validated frames now available: {available} of {expected} expected":
        "Frames validados disponibles ahora: {available} de {expected} esperados",
    "Frames processed in all runs: {count}": "Frames procesados en todas las ejecuciones: {count}",
    "Bytes produced: {count}": "Bytes generados: {count}",
    "Average FPS: {fps:.6f}": "FPS promedio: {fps:.6f}",
    "Average FPS: n/a (no frames processed)": "FPS promedio: n/a (sin frames procesados)",
    "Projects": "Proyectos",
    "| Project | State | Processed | Reused | Available | Bytes | Processing | Warnings |":
        "| Proyecto | Estado | Procesados | Reutilizados | Disponibles | Bytes | Procesamiento | Avisos |",
    "Final message:": "Mensaje final:",
    "mode must be one of: {names}": "mode debe ser uno de: {names}",
    "The saved selection {path} cannot be read: {error}":
        "No se puede leer la selección guardada {path}: {error}",
    "the manual selection": "la selección manual",
    "Selected by hand": "Selección a mano",
    "No points": "Sin puntos",
    "No clip matches {pattern}": "Ningún plano coincide con {pattern}",
    "The input changed after selecting it by hand. Select it again":
        "La entrada cambió después de seleccionarla a mano. Vuelva a seleccionarla",
    "This Sammie cannot select clips by hand: sammie/select_points.py is missing":
        "Este Sammie no permite seleccionar a mano: falta sammie/select_points.py",
    "Selecting by hand needs a desktop, and there is no display here":
        "Seleccionar a mano necesita un escritorio, y aquí no hay pantalla",
    "There are no clips to select by hand": "No hay planos que seleccionar a mano",
    "Selection saved=%s: %s": "Selección guardada=%s: %s",
    "Sammie could not open=%s: %s": "Sammie no pudo abrir=%s: %s",
    "Not selected=%s": "Sin seleccionar=%s",
    "Opening Sammie. Clips to select by hand: %d": "Abriendo Sammie. Planos para seleccionar a mano: %d",
    "{path} could not be set aside: {error}": "No se pudo apartar {path}: {error}",
    "Previous output set aside=%s: %s": "Salida anterior apartada=%s: %s",
    "Manual selection finished. Clips still to look at: %d":
        "Selección manual terminada. Planos por mirar: %d",
    "Clips added while rendering: %d": "Planos añadidos durante el render: %d",
    "The queue will try again: %s": "La cola volverá a intentarlo: %s",
    "Waiting for new clips": "Esperando planos nuevos",
    "the wait for new clips": "la espera de planos nuevos",
    # When this computer renders
    '{key} must be like "20:00-07:00"': '{key} debe ser como "20:00-07:00"',
    "The GPU does not answer": "La GPU no responde",
    "The GPU does not work: {error}": "La GPU no funciona: {error}",
    "There is little space in {path}: {free:.1f} GB free, and min_free_gb is {needed:g}":
        "Queda poco espacio en {path}: {free:.1f} GB libres, y min_free_gb es {needed:g}",
    "This computer can render again": "Este equipo ya puede volver a renderizar",
    "It is not known whether somebody uses this computer, so only_when_idle does nothing: %s":
        "No se puede saber si alguien usa este equipo, así que only_when_idle no hace nada: %s",
    "It only renders from {hours}": "Solo renderiza de {hours}",
    "Somebody is using this computer. It goes on after {minutes:g} minutes without keyboard or mouse":
        "Alguien está usando este equipo. Seguirá tras {minutes:g} minutos sin teclado ni ratón",
    "Waiting: %s": "En espera: %s",
    # Render machine
    "The folder does not exist: {path}": "La carpeta no existe: {path}",
    "This is not a folder of render jobs: {path}": "No es una carpeta de trabajos de render: {path}",
    "A new folder of render jobs must be empty: {path}":
        "Una carpeta nueva de trabajos de render debe estar vacía: {path}",
    "The folder of render jobs is from another version ({version}): {path}":
        "La carpeta de trabajos de render es de otra versión ({version}): {path}",
    "The folder of render jobs cannot be used: {error}": "No se puede usar la carpeta de trabajos de render: {error}",
    "jobs_dir and {name} cannot overlap": "jobs_dir y {name} no pueden solaparse",
    "work_dir and output_dir cannot overlap": "work_dir y output_dir no pueden solaparse",
    "models can only have: {names}": "models solo puede tener: {names}",
    "Ready to receive jobs: {path}": "Lista para recibir trabajos: {path}",
    "Render machine %s ready: %s": "Máquina de render %s lista: %s",
    "The shared folder is available again": "La carpeta compartida vuelve a estar disponible",
    "Waiting for the shared folder: %s": "Esperando la carpeta compartida: %s",
    "The render machine was stopped": "Se detuvo la máquina de render",
    "Taking a job that was left halfway=%s": "Se retoma un trabajo que quedó a medias=%s",
    "It was left halfway {count} times. It may be what stops the render machines":
        "Quedó a medias {count} veces. Puede que sea lo que detiene las máquinas de render",
    "Job=%s sent by %s from %s": "Trabajo=%s enviado por %s desde %s",
    "The job was deleted or taken by another machine, so this result is discarded=%s":
        "Otra máquina tomó el trabajo o se borró, así que este resultado se descarta=%s",
    "There is not enough space in {path}: {needed:.1f} GB are needed and there are {free:.1f} GB":
        "No hay espacio suficiente en {path}: hacen falta {needed:.1f} GB y hay {free:.1f} GB",
    "The project is not complete: {path}": "El proyecto no está completo: {path}",
    "This job cannot be used, look at the permissions of its folder=%s: %s":
        "Este trabajo no se puede usar, revise los permisos de su carpeta=%s: %s",
    "This folder cannot be read, so its clips are left out: {error}":
        "No se puede leer esta carpeta, así que se omiten sus planos: {error}",
    "Linked folders are not followed, so its clips are left out: {path}":
        "Las carpetas enlazadas no se siguen, así que se omiten sus planos: {path}",
    "The name has characters that are not UTF-8. Rename it: {path}":
        "El nombre tiene caracteres que no son UTF-8. Cámbielo: {path}",
    "The input cannot be read: {error}": "No se puede leer la entrada: {error}",
    "This clip is left out=%s: %s": "Se omite este plano=%s: %s",
    "Another queue is using the output folder {path}: {error}":
        "Otra cola está usando la carpeta de salidas {path}: {error}",
    "The output folder cannot be locked, so do not use it with two queues at once: %s":
        "No se puede bloquear la carpeta de salidas, así que no la use con dos colas a la vez: %s",
    "The result could not be delivered=%s: %s": "No se pudo entregar el resultado=%s: %s",
    "Finished job=%s state=%s %s": "Trabajo terminado=%s estado=%s %s",
}

_spanish = False


def set_language(language: str) -> None:
    global _spanish
    _spanish = language == "es"


def tr(text: str, /, **values: object) -> str:
    """Return the message in the chosen language, with its values."""
    return (SPANISH.get(text, text) if _spanish else text).format(**values)
