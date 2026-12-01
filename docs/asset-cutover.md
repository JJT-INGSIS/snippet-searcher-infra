# Activación operativa de Asset/Azurite

Instalar `stack.asset.yaml` no cambia el proveedor de Snippets. La transición
de datos es explícita: `scripts/asset_cutover.py dev|prod`, como root en la VM
correspondiente, desde una revisión que también incluya `asset_probe.py`.
Ejecutarla primero en DEV, verificar el resultado y después en PROD.

## Decisiones y garantías

- **Corte con mantenimiento:** toma el mismo `deploy.lock` que el CD, exige que
  no haya una operación pendiente, pausa NGINX y después Snippets. Impide que el
  inventario cambie durante la copia; el costo es una interrupción temporal.
  No se implementan escrituras dobles ni un fallback silencioso a local.
- **Mismas referencias:** copia cada archivo UUID en una envoltura
  `snippet-content-v1`, conservando exactamente el código UTF-8 y su UUID. No
  modifica IDs, propietarios, tests ni referencias de la base. Verifica también
  que existan los originales actuales, formatos actuales y snapshots retenidos
  o de revalidaciones pendientes. Copia todos los archivos UUID, incluso los
  huérfanos: consume más almacenamiento, pero evita una eliminación incidental.
- **Backup antes de escribir:** guarda el release, la especificación del servicio,
  un dump de PostgreSQL y un archivo de los contenidos en
  `/var/backups/snippet-searcher/<ambiente>/asset-cutover-<id>/`, con acceso privado.
  Lee de vuelta el archivo comprimido y verifica hashes; comprueba que el dump
  tenga un catálogo válido. Esto no equivale a un ensayo completo de restauración
  de PostgreSQL. El backup está en el mismo disco: no protege de perder la VM.
- **No sobrescribir:** consulta cada clave remota. Si existe con otro contenido,
  aborta; si falta, la crea y vuelve a leerla. Una respuesta incierta no dispara
  un reintento automático. Una nueva ejecución puede reconocer copias compatibles.
- **Activación persistente:** cambia solamente la configuración de storage de
  Snippets y `release.json`. Conserva imágenes, Auth0, New Relic, workers, secretos,
  bases y volúmenes. Registra un probe en el formato que acepta el CD existente,
  para que futuros despliegues comprueben Asset y conserven el proveedor elegido.
- **Fuente conservada:** no elimina el volumen local. Después del corte queda
  desactualizado porque las nuevas escrituras van a Asset; no es un rollback
  válido sin una migración inversa de esas escrituras.

Azurite persiste en el volumen `asset_blobs` de cada Swarm. Asset y Azurite son
internos: no se agregan rutas públicas ni puertos publicados. El código deja
de guardarse mediante el proveedor local de Snippets, aunque los blobs de
Azurite siguen físicamente en el disco de la VM, no en Azure Blob administrado.

## Ejecución y comprobación

Revisar antes el release efectivo y la salud de Asset, Azurite y Snippets.
Usar una unidad de systemd para que el proceso no dependa de mantener una
conexión abierta:

```bash
sudo systemd-run --unit=snippet-asset-cutover-dev --property=Type=exec \
  /usr/bin/python3 /ruta/revisada/scripts/asset_cutover.py dev
sudo journalctl -u snippet-asset-cutover-dev --no-pager
```

Exigir `COMPLETED`, ausencia de `pending.json`, proveedor `asset` tanto en el
release como en el servicio efectivo y servicios saludables. Comprobar desde la
UI un snippet previo y una creación/edición nueva; verificar su objeto remoto.
La operación genera un journal en `operations/`, un registro en `history/` y un
`receipt.json` junto al backup. Ninguno imprime el código ni secretos.

En DEV, si falta el runtime, se puede renderizar el overlay existente, conservar
únicamente `asset-service`, `azurite` y `asset_blobs`, y declarar la red
`snippet-searcher-dev_default` como externa. Validar con `docker stack config` y
ejecutar `install_asset_runtime.py documento.json`: instala sólo esos dos
servicios, sin `--prune`, y comprueba que los servicios previos no hayan cambiado.
No usar un documento que declare aplicaciones o secretos.

```bash
python3 scripts/install_asset_runtime.py --render > /tmp/asset-runtime-dev.json
docker stack config -c /tmp/asset-runtime-dev.json >/dev/null
# En la VM DEV, con el documento previamente revisado y copiado:
sudo python3 scripts/install_asset_runtime.py /ruta/asset-runtime-dev.json
```

## Interrupciones y recuperación

Antes del commit del proveedor, un fallo devuelve Snippets a su configuración
local original y reabre el ingreso. Las copias remotas parciales se conservan.
Después del commit, el fallo queda registrado como `FORWARD_RECOVERY_REQUIRED`:
no vuelve automáticamente a una fuente local que puede haber quedado obsoleta.

Si se interrumpió el proceso, investigar el journal y corregir la causa antes de:

```bash
sudo python3 /ruta/revisada/scripts/asset_cutover.py dev --recover
```

Este comando exige el pendiente específico de esta migración y el mismo lock.
Reanuda el proveedor que quedó confirmado en `release.json`, sin recopiado ni
eliminación de datos. Volver a comprobar la UI y los servicios antes de dar por
resuelta la recuperación. Sustituir `dev` por `prod` únicamente en la VM PROD.

## Corte realizado el 29 de noviembre de 2026

| Ambiente | Objetos copiados y verificados | Referencias requeridas al corte | Finalización UTC |
| --- | ---: | ---: | --- |
| DEV | 175 | 173 | 19:26:13 |
| PROD | 11 | 10 | 19:28:08 |

Ambos terminaron `COMPLETED`, sin `pending.json`, con `asset` en el release y en
el servicio efectivo. Todos los servicios quedaron saludables antes del apagado.
Se conservaron las imágenes, Auth0, APM, publicador/consumidor y las bases.
Después del reinicio de Snippets se volvieron a leer tres referencias activas
por ambiente y el probe de CD. No se afirma un ensayo nuevo de restauración de
base ni de pérdida de la VM.

Backups privados en cada VM:

- DEV: `/var/backups/snippet-searcher/dev/asset-cutover-3381a3723d414ef9b9c502537b24bdb9/`.
- PROD: `/var/backups/snippet-searcher/prod/asset-cutover-af82df3e593d47d08ba8222bc6b212ef/`.

Prueba real desde UI con `Verificacion Asset 29-11`: login y creación en DEV;
en PROD, lectura de `prueba-subida`, creación, edición y ejecución completada con
salida `Asset actualizado`. Se comprobó por la referencia de PostgreSQL que el
contenido nuevo y editado estaba en Asset y no existía en el volumen local.
Quedó un snippet de verificación en cada ambiente. Los archivos originales no
se borraron y los permisos existentes no se modificaron.

Las VMs se apagaron al finalizar por pedido de Thiago. El proveedor queda
persistido para el próximo arranque; la web no estará disponible mientras la VM
permanezca apagada.
