# Samosa API notes / Notas de API de Samosa

The queue is a client of the local headless Samosa service. It does not
implement tracking or matting itself, and it never exposes the service beyond
the configured loopback address.

La cola es un cliente del servicio headless local de Samosa. No implementa el
tracking ni el matting, y nunca expone el servicio fuera de la dirección
loopback configurada.

## Lifecycle / Ciclo de vida

For every `.sammie` project, the request order is:

1. `GET /health`
2. `POST /api/project/load` with `{"path": "/absolute/project.sammie"}`
3. `POST /api/settings` with `{"matany_model": "VideoMaMa"}` (or the selected model)
4. `POST /api/propagate`
5. Poll `GET /api/job?id=...` until completion
6. `POST /api/matting`
7. Poll `GET /api/job?id=...` until completion
8. `POST /api/export`
9. Poll `GET /api/job?id=...` until completion

Para cada proyecto `.sammie`, el orden de peticiones es el anterior. La cola
exige que `/health` confirme el repositorio Sammie esperado, CUDA y
`mock=false`; una respuesta HTTP aislada no basta.

## Export contract / Contrato de exportación

```json
{
  "output_type": "Matting-Matte",
  "format": "png",
  "object_id": -1,
  "output_dir": "<attempt staging directory>",
  "name": "<output directory name>"
}
```

The API must return `result.sequence=true`, an absolute `folder` inside the
attempt staging directory, an absolute first-frame `path` in that folder, and
`frame_count` equal to the loaded project's `total_frames`. The queue validates
the complete contiguous PNG sequence as RGB `uint8` with equal channels and
the expected dimensions before promotion.

La respuesta debe devolver `result.sequence=true`, un `folder` absoluto dentro
del staging del intento, el `path` absoluto del primer frame y un `frame_count`
igual a `total_frames`. La cola valida la secuencia PNG contigua completa como
RGB `uint8`, canales iguales y dimensiones esperadas antes de promocionarla.

## Process ownership / Propiedad del proceso

The queue starts Samosa with the configured Sammie Python, `--repo`,
`SAMMIE_REPO`, an isolated `SAMOSA_SESSION_ROOT`, a parent PID and a client
token. It only calls `/shutdown` on that child. On cancellation it calls
`/api/job/cancel`, then escalates to `/shutdown`, `SIGTERM`, and `SIGKILL` within
bounded timeouts. A second queue instance is rejected by the state lock.

La cola solo apaga el hijo que ella misma inició. En una interrupción solicita
cancelación, escala de forma acotada y devuelve código `130`; no reutiliza ni
mata un servidor preexistente que ocupe el puerto.
