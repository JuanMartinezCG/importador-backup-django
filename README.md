# Importador de backups para Django

Script de consola que carga un **backup de PostgreSQL** (`pg_dump` en formato texto, bloques `COPY`) en la base de datos de **cualquier proyecto Django**, usando los propios modelos del proyecto.

Sirve, por ejemplo, para pasar los datos de un servidor a una base local de pruebas (SQLite) o a otra instancia de PostgreSQL, aunque el esquema haya cambiado un poco entre versiones.

## Qué hace

- **Lee el `.sql` sin restaurarlo**: interpreta los bloques `COPY ... FROM stdin` y sus escapes (`\t`, `\n`, `\N`, octal, hexadecimal). Funciona con UTF-8 o Latin-1, y con saltos de línea LF o CRLF.
- **Ordena por dependencias**: las tablas referenciadas por una FK se cargan antes, y también las tablas ManyToMany.
- **Convierte cada valor con el campo de Django**: booleanos `t`/`f`, fechas con zona horaria, decimales, UUID, JSON...
- **Columnas por nombre**: cruza las columnas del backup con las del modelo actual. Las tablas o columnas renombradas se configuran al inicio del script.
- **No se detiene por datos sucios**:
  - Valores vacíos en columnas obligatorias: toman el valor por defecto del modelo.
  - Valores repetidos en campos únicos: se conserva el primero; en los siguientes el campo queda en `NULL` o se omite la fila.
  - FK hacia registros que no existen: quedan en `NULL` o se omite la fila.
- **Se puede repetir sin duplicar**: si el modelo tiene un campo único de identidad (por defecto `unique_id`, un UUID), los registros que ya están en la base se omiten. Si su `id` lo usa otro registro, se insertan con un `id` nuevo y se redirigen sus FK.
- **Deja rastro**: todo lo ajustado u omitido queda en `importaciones/<fecha>/reporte.csv`.
- **Revisa el esquema**: compara los tipos de las columnas de la base destino con los modelos y avisa antes de cargar. En PostgreSQL puede corregirlos con `--corregir-columnas`.

## Requisitos

- Python 3.9 o superior.
- Un proyecto Django (probado con Django 4.2) con sus dependencias instaladas.
- `psycopg2` o `psycopg` si la base destino es PostgreSQL.

## Uso

Copia `inserciones.py` dentro del proyecto Django (por ejemplo en `tools/`) y ejecútalo con el entorno virtual del proyecto activo:

```bash
python tools/inserciones.py                        # menú interactivo
python tools/inserciones.py backup.sql --simular   # muestra qué haría, sin cambiar nada
python tools/inserciones.py backup.sql --sql       # genera los .sql para revisarlos
python tools/inserciones.py backup.sql --aplicar   # carga los datos (pide confirmación)
```

El script busca `manage.py` hacia arriba desde su carpeta, toma `DJANGO_SETTINGS_MODULE` de ahí y arranca Django.

### Base de datos destino

Por defecto se pregunta al arrancar. También se puede indicar con `--db` o con la variable de entorno `INSERCIONES_DB`:

```bash
--db postgresql://usuario@servidor:5432/base   # PostgreSQL (pide la contraseña)
--db ruta/otra_base.sqlite3                     # otro archivo SQLite
--db prod                                       # DATABASES del bloque `if prod:` de settings.py, si existe
```

### Otras opciones

| Opción | Qué hace |
| --- | --- |
| `--migrar` | Ejecuta `migrate` si la base destino está vacía. |
| `--si` | No pide confirmaciones (sin `--db` usa la base de `settings`). |
| `--forzar` | Carga aunque las columnas de la base no coincidan con los modelos. |
| `--corregir-columnas` | En PostgreSQL, corrige las columnas que no coinciden con los modelos y reescribe lo ya cargado en ellas. |
| `--reparar tabla.columna[,...]` | Reescribe esas columnas desde el backup en registros ya cargados (mismo campo de identidad). |

## Configuración

Al inicio de `inserciones.py`:

| Variable | Para qué |
| --- | --- |
| `MODELOS` | Lista de modelos (`"app.Modelo"`). Si es `None` se usa `settings.INSERCIONES_MODELOS` o, si tampoco existe, todos los modelos de las apps propias del proyecto. |
| `MODELOS_EXTRA` / `EXCLUIR` | Modelos que se agregan o que nunca se cargan. |
| `INCLUIR_DEPENDENCIAS` | Carga también los modelos referenciados por FK/ManyToMany. |
| `TABLAS_ORIGEN` | `{tabla_actual: tabla_en_backup}` para tablas renombradas. |
| `COLUMNAS_RENOMBRADAS` | `{tabla: {columna_actual: columna_en_backup}}`. |
| `MAPEO_POR_CAMPO` | Tablas no cargadas cuyos ids pueden diferir y se emparejan por un campo (por defecto `auth_group` por `name`). |
| `IDENTITY_FIELD` | Campo único que identifica un registro entre bases (por defecto `unique_id`). |
| `BATCH_SIZE` | Filas por transacción al aplicar. |

## Cómo generar el backup

El script necesita el formato **texto con `COPY`** (el predeterminado de `pg_dump`); no sirve con `--inserts` ni con el formato personalizado (`-Fc`):

```bash
pg_dump -h servidor -U usuario -d base --data-only -f backup.sql
```

## Aviso

Prueba siempre primero con `--simular` y sobre una copia de la base. El script inserta datos y nunca borra registros; solo `--reparar` (reescribe columnas de registros ya cargados) y `--corregir-columnas` (altera columnas en PostgreSQL) modifican lo que ya existe.

## Licencia

Distribuido bajo la licencia MIT. Consulta el archivo [LICENSE](LICENSE).
