# Cómo probar el importador

La prueba tiene dos partes:

1. **Con el proyecto de ejemplo** (`ejemplo/`). Toma unos 10 minutos y no toca ninguna base real. Sirve para ver que el script funciona y para conocer su salida.
2. **Con un proyecto real**, siempre contra una base **de prueba** (SQLite nueva o una copia). Nunca contra producción.

Todos los comandos son para **PowerShell** en Windows.

---

## Parte 1 · Proyecto de ejemplo

### 1.1 Preparar el entorno

```powershell
cd C:\Users\oo199\Desktop\Proyectos\importador-backup-django\ejemplo
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install "Django>=4.2,<5"
```

> Si PowerShell bloquea `Activate.ps1`, ejecuta una vez
> `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` y vuelve a intentarlo.

### 1.2 Crear la base vacía

```powershell
python manage.py migrate
```

Esto crea `db.sqlite3` con las tablas `ventas_cliente` y `ventas_factura`.

### 1.3 Qué trae el backup de ejemplo

`backup_ejemplo.sql` tiene casos difíciles a propósito:

| Tabla | Fila | Caso |
| --- | --- | --- |
| `ventas_cliente` | id 3 | Repite el email del cliente 1, y el email es único. |
| `ventas_factura` | id 10 | La nota tiene un tabulador escapado (`\t`). |
| `ventas_factura` | id 11 | La nota es `NULL` (`\N`), pero en el modelo es obligatoria. |
| `ventas_factura` | id 12 | Apunta al cliente 99, que no existe. |
| `tabla_que_no_existe` | — | No corresponde a ningún modelo; debe ignorarse. |

### 1.4 Simular (no cambia nada)

```powershell
python ..\inserciones.py backup_ejemplo.sql --simular
```

**Resultado esperado** en la tabla "Qué se va a cargar":

| Tabla | Backup | Insertar | Ajust. | Omit. |
| --- | --- | --- | --- | --- |
| `ventas_cliente` | 3 | 3 | 1 | 0 |
| `ventas_factura` | 3 | 2 | 1 | 1 |

También debe crear `importaciones\<fecha>\reporte.csv`. Ábrelo con Excel; debe decir:
- cliente 3: email repetido, queda en NULL (AJUSTADA);
- factura 11: nota vacía, toma el valor por defecto (AJUSTADA);
- factura 12: el cliente 99 no existe (OMITIDA).

### 1.5 Ver el SQL que generaría (opcional)

```powershell
python ..\inserciones.py backup_ejemplo.sql --sql
```

Crea archivos `.sql` en `importaciones\<fecha>\` para revisar los `INSERT` antes de aplicar nada.

### 1.6 Aplicar

```powershell
python ..\inserciones.py backup_ejemplo.sql --aplicar
```

Confirma con `s` cuando lo pida. Debe terminar con:
`ventas_cliente: 3/3 insertadas` y `ventas_factura: 2/2 insertadas`.

### 1.7 Revisar los datos cargados

```powershell
python manage.py shell -c "from ventas.models import *; [print(c.id, c.nombre, c.email, c.activo) for c in Cliente.objects.order_by('id')]; [print(f.id, f.cliente_id, f.total, f.fecha, repr(f.nota)) for f in Factura.objects.order_by('id')]"
```

Debe verse:
- 3 clientes. El cliente 2 tiene `activo = False` (en el backup era `f`). El cliente 3 tiene `email = None`.
- 2 facturas: la 10 y la 11. La 10 tiene la nota `'Primera\tcon tab'`, con un tabulador real. La 11 tiene la nota `''`. Los totales tienen sus decimales y las fechas su zona horaria.

### 1.8 Repetir: no debe duplicar

```powershell
python ..\inserciones.py backup_ejemplo.sql --aplicar
```

Esta vez la columna **Insertar** debe estar en **0** y **Ya están** en 3 y 2. Revisa con el comando de 1.7 que sigue habiendo 3 clientes y 2 facturas.

### 1.9 Probar el menú interactivo

```powershell
python ..\inserciones.py
```

Recorre las opciones: base destino, archivo de backup y modo. Así ves lo que verá quien lo use sin argumentos.

### 1.10 Limpiar

```powershell
deactivate
Remove-Item db.sqlite3, importaciones -Recurse -Force
```

La carpeta `.venv` puedes dejarla para la próxima prueba; está en `.gitignore`.

---

## Parte 2 · Proyecto real (base de prueba)

> **Regla:** la primera vez, el destino siempre es una base nueva o una copia.
> El script nunca borra registros, pero `--reparar` y `--corregir-columnas` sí modifican datos que ya existen.

### 2.1 Conseguir un backup en el formato correcto

Debe ser **texto plano con COPY**, que es el formato predeterminado de `pg_dump`. No sirven `--inserts` ni `-Fc`:

```powershell
pg_dump -h SERVIDOR -U USUARIO -d BASE --data-only -f backup.sql
```

Para comprobar el formato, ábrelo y busca líneas como `COPY public.tabla (col1, col2, ...) FROM stdin;`.

### 2.2 Copiar el script al proyecto

Copia `inserciones.py` a la carpeta `tools\` del proyecto Django y activa el entorno virtual de ese proyecto.

### 2.3 Elegir los modelos (opcional)

Si no configuras nada, carga **todos los modelos de las apps propias** del proyecto. Para limitarlo, edita `MODELOS` al inicio del script:

```python
MODELOS = ["app.Modelo1", "app.Modelo2"]
```

Otra opción es definir `INSERCIONES_MODELOS` en `settings.py`.

### 2.4 Simular contra una SQLite nueva

```powershell
python tools\inserciones.py backup.sql --simular --db prueba_importacion.sqlite3 --migrar
```

- `--db` apunta a un archivo nuevo, así no toca la base del proyecto.
- `--migrar` crea las tablas porque la base está vacía.

Revisa:
- **Avisos de columnas**: el script compara el esquema y avisa si una columna del backup no existe en el modelo o tiene otro tipo. Si una columna cambió de nombre, agrégala en `COLUMNAS_RENOMBRADAS`.
- **Omitidas**: deberían ser pocas. Abre `reporte.csv` y confirma que cada una tiene un motivo razonable.

### 2.5 Aplicar y comparar cantidades

```powershell
python tools\inserciones.py backup.sql --aplicar --db prueba_importacion.sqlite3
```

Compara el número de filas de las tablas principales con el servidor de origen:

```sql
-- En PostgreSQL (origen):
SELECT count(*) FROM app_modelo;
```

```powershell
# En la base de prueba:
python manage.py shell -c "from app.models import Modelo; print(Modelo.objects.count())"
```

La diferencia debe coincidir exactamente con las filas **omitidas** del reporte.

### 2.6 Revisar registros a mano

Abre la aplicación apuntando a `prueba_importacion.sqlite3`, o usa `manage.py shell`. Revisa 3 o 4 registros con relaciones (FK y ManyToMany), fechas, decimales y textos con tildes o saltos de línea.

### 2.7 Repetir para confirmar que no duplica

Ejecuta otra vez el comando de 2.5. **Insertar** debe quedar en 0, siempre que los modelos tengan `unique_id`. Los que no lo tienen se emparejan por `id`.

---

## Lista de comprobación

- [ ] La simulación (1.4) muestra exactamente las cantidades esperadas.
- [ ] `reporte.csv` explica cada fila ajustada u omitida.
- [ ] Los datos cargados (1.7) tienen bien los booleanos, `NULL`, decimales, fechas y tabuladores.
- [ ] La segunda ejecución (1.8) no inserta nada.
- [ ] Con el proyecto real, las cantidades cuadran con el origen menos las omitidas.
- [ ] Ninguna prueba usó la base de producción.

## Problemas frecuentes

| Mensaje | Causa y solución |
| --- | --- |
| `No se encontró manage.py` | Ejecuta el script desde la carpeta del proyecto o cópialo dentro de él. |
| `El archivo no tiene bloques COPY` | El backup se hizo con `--inserts` o `-Fc`. Repítelo como en 2.1. |
| `No module named 'django'` | No está activo el entorno virtual del proyecto. |
| `No module named 'psycopg2'` | El destino es PostgreSQL: `pip install psycopg2-binary`. |
| Muchas filas omitidas por FK | Falta cargar el modelo referenciado: revisa `INCLUIR_DEPENDENCIAS` y `EXCLUIR`. |
