"""
inserciones.py
==============
Carga los datos de un backup de PostgreSQL (pg_dump en formato COPY, texto
plano) en la base de datos de un proyecto Django (settings.DATABASES: SQLite,
PostgreSQL u otra base que se elija al arrancar).

Es genérico: sirve para cualquier proyecto Django y cualquier backup.
- Se conecta con Django, así que usa la base de datos y los modelos del
  proyecto donde se copie (no hay rutas ni tablas fijas).
- Modelos a cargar: la lista MODELOS de abajo, o settings.INSERCIONES_MODELOS,
  o (si no hay ninguna) todos los modelos de las apps propias del proyecto
  (+ MODELOS_EXTRA). Se ordenan automáticamente por dependencias (las FK se
  cargan antes) e incluyen sus tablas ManyToMany.
- Columnas: se cruzan por nombre entre el backup y el modelo actual. Las que
  cambiaron de nombre se configuran en COLUMNAS_RENOMBRADAS / TABLAS_ORIGEN.
- Cada valor se convierte con el campo de Django (booleanos 't'/'f', fechas con
  zona horaria, números, UUID, textos con \\t \\r \\n escapados por COPY...).
- Valores faltantes o vacíos en columnas NOT NULL: valor por defecto del modelo
  (o uno neutro según el tipo: '', 0, False, fecha de creación).
- Valores repetidos en campos únicos (ej. un código o un email): se deja
  el primero; en los siguientes el campo queda NULL (si lo permite) o la fila se
  omite. FK hacia filas que no existen: NULL (si lo permite) o se omite la fila.
- Filas cuyo id ya existe en la base se omiten: se puede volver a ejecutar sin
  duplicar (por ejemplo, después de corregir algo).
- Todo lo ajustado u omitido queda en importaciones/<fecha>/reporte.csv.

Uso (copie el script dentro del proyecto Django, ej. tools/):
    python tools/inserciones.py                       -> menú interactivo (pregunta la base destino)
    python tools/inserciones.py backup.sql --simular  -> solo muestra qué haría
    python tools/inserciones.py backup.sql --sql      -> genera los .sql para revisar
    python tools/inserciones.py backup.sql --aplicar  -> carga (pide confirmación)

Base destino (por defecto se pregunta; la opción 1 es la de settings.DATABASES):
    --db prod                                         -> PostgreSQL del bloque `if prod:` de settings.py (opcional)
    --db postgresql://usuario@servidor:5432/base      -> PostgreSQL (pide la contraseña)
    --db ruta\\otra_base.sqlite3                        -> otro archivo SQLite
    (o la variable de entorno INSERCIONES_DB con el mismo valor)
Otras opciones:
    --migrar  crea las tablas (manage.py migrate) si la base destino está vacía
    --si      no pide confirmaciones (sin --db usa la base de settings)
    --forzar  carga aunque las columnas de la base no coincidan con los modelos
    --corregir-columnas  corrige en la base (PostgreSQL) las columnas que no coinciden
              con los modelos y reescribe desde el backup lo ya cargado en ellas
    --reparar tabla.columna[,...]  reescribe esas columnas desde el backup en los
              registros que ya están en la base (mismo IDENTITY_FIELD)
Registros: si el modelo tiene un campo único IDENTITY_FIELD (por defecto "unique_id",
un UUID) se identifican por él: si ya están en la base se omiten; si su id lo usa otro
registro se insertan con un id nuevo y sus FK se redirigen. Sin ese campo se usa el id.
"""
import csv
import datetime as dt
import os
import re
import sys
import time
from collections import defaultdict
from pathlib import Path

# ─── CONFIGURACIÓN ─────────────────────────────────────────────────────────
# Modelos a cargar ("app_label.Modelo"). El orden no importa: se ordena por dependencias.
#   None -> settings.INSERCIONES_MODELOS si existe; si no, todos los modelos de las
#           apps propias del proyecto (las que están dentro de la carpeta del proyecto).
#   Ej.: MODELOS = ["ventas.Cliente", "ventas.Factura", "inventario.Producto"]
MODELOS = None
# Modelos que se cargan además de los anteriores.
MODELOS_EXTRA = []
# Cargar también los modelos de los que dependen los anteriores (FK/ManyToMany),
# ej. el modelo de usuario si una tabla tiene user_id.
INCLUIR_DEPENDENCIAS = True
# Modelos que nunca se cargan (ni como dependencia). Ej.: "cuentas.User".
EXCLUIR = []

# Tabla del backup de la que sale una tabla actual, cuando cambió de nombre.
#   Ej.: {"inventario_producto_bodegas": "inventario_producto_bodega"}
TABLAS_ORIGEN = {}
# {tabla: {columna_actual: columna_en_backup}} para columnas renombradas.
#   Ej.: {"inventario_producto": {"peso": "peso_kg"}}
COLUMNAS_RENOMBRADAS = {}
# Tablas que NO se cargan pero que se referencian por FK y cuyos ids pueden ser
# distintos entre el backup y la base nueva: se emparejan por este campo.
# Ej.: un grupo (rol) "Supervisor" puede tener id 4 en el backup y 3 aquí.
MAPEO_POR_CAMPO = {
    "auth_group": "name",
}
# Campo único (normalmente un UUID) que identifica un registro entre bases distintas.
# Los modelos que no lo tienen se emparejan por id.
IDENTITY_FIELD = "unique_id"

# Apps internas de Django: sus ids (permisos, content types...) cambian entre
# instalaciones, nunca se cargan como dependencia.
APPS_DE_DJANGO = {"auth", "contenttypes", "admin", "sessions", "sites", "authtoken"}

BATCH_SIZE = 1000                 # filas por transacción al aplicar
OUTPUT_DIR_NAME = "importaciones"  # carpeta (en la raíz del proyecto) para reportes y .sql
# ────────────────────────────────────────────────────────────────────────────

RED, GREEN, YELLOW, CYAN = "\033[91m", "\033[92m", "\033[93m", "\033[96m"
BOLD, DIM, RESET = "\033[1m", "\033[2m", "\033[0m"
WIDTH = 78
if os.name == "nt":
    os.system("")  # activa los colores ANSI en la consola de Windows
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


# ══════════════════════════════════════════════════════════════════════════
# INTERFAZ DE CONSOLA
# ══════════════════════════════════════════════════════════════════════════
def clear_screen():
    if sys.stdout.isatty():
        os.system("cls" if os.name == "nt" else "clear")


def banner():
    title = "Django · Carga de backup PostgreSQL"
    sub = "pg_dump (COPY)  →  base de datos del proyecto"
    print(f"{CYAN}╔{'═' * (WIDTH - 2)}╗")
    print(f"║{RESET}{BOLD}{title.center(WIDTH - 2)}{RESET}{CYAN}║")
    print(f"║{RESET}{DIM}{sub.center(WIDTH - 2)}{RESET}{CYAN}║")
    print(f"╚{'═' * (WIDTH - 2)}╝{RESET}")


def section(title):
    print(f"\n{CYAN}── {RESET}{BOLD}{title}{RESET} {CYAN}{'─' * max(3, WIDTH - len(title) - 4)}{RESET}")


def option(key, text, detail=None, recommended=False):
    tag = f"  {GREEN}(recomendada){RESET}" if recommended else ""
    print(f"  {CYAN}[{key}]{RESET} {text}{tag}")
    if detail:
        print(f"      {DIM}{detail}{RESET}")


def info(label, value):
    print(f"  {DIM}{label:<10}{RESET} {value}")


def ask(text, default=None):
    hint = f" {DIM}[{default}]{RESET}" if default not in (None, "") else ""
    try:
        value = input(f"\n  {CYAN}›{RESET} {text}{hint}: ").strip()
    except (EOFError, KeyboardInterrupt):
        sys.exit(f"\n\n  {YELLOW}Cancelado. No se cambió nada.{RESET}")
    return value or (default or "")


def ask_option(valid, default):
    while True:
        value = ask("Seleccione una opción", default)
        if value in valid:
            return value
        print(f"  {RED}Opción no válida.{RESET}")


# ══════════════════════════════════════════════════════════════════════════
# ARRANQUE DE DJANGO (detecta el proyecto donde está copiado el script)
# ══════════════════════════════════════════════════════════════════════════
def find_project_root():
    for base in (Path(__file__).resolve().parent, Path.cwd()):
        for folder in (base, *base.parents):
            if (folder / "manage.py").is_file():
                return folder
    sys.exit("No se encontró manage.py: copie el script dentro del proyecto (ej. tools/).")


def load_settings(root):
    match = re.search(r"DJANGO_SETTINGS_MODULE['\"]\s*,\s*['\"]([\w.]+)['\"]",
                      (root / "manage.py").read_text(encoding="utf-8", errors="ignore"))
    if not match and "DJANGO_SETTINGS_MODULE" not in os.environ:
        sys.exit("No se encontró DJANGO_SETTINGS_MODULE en manage.py: defínalo como variable de entorno.")
    if match:
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", match.group(1))
    sys.path.insert(0, str(root))
    os.chdir(root)  # settings con rutas relativas
    from django.conf import settings as django_settings
    return django_settings


def prod_database_config():
    """DATABASES['default'] del bloque `if prod:` de settings.py, aunque prod sea False.

    Ejecuta solo ese bloque, con las variables ya definidas en settings
    (BASE_DIR, os, variables de entorno...). Devuelve (config | None, motivo).
    """
    import ast
    import importlib
    module = importlib.import_module(os.environ["DJANGO_SETTINGS_MODULE"])
    path = Path(module.__file__)
    tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))

    def prod_branch(node):
        """Cuerpo que corresponde a prod=True: `if prod:` / `if prod == True:` / `if not prod: ... else:`."""
        test = node.test
        if isinstance(test, ast.Name) and test.id == "prod":
            return node.body
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not) \
                and isinstance(test.operand, ast.Name) and test.operand.id == "prod":
            return node.orelse
        if isinstance(test, ast.Compare) and isinstance(test.left, ast.Name) and test.left.id == "prod" \
                and len(test.ops) == 1 and isinstance(test.comparators[0], ast.Constant) \
                and test.comparators[0].value is True:
            return node.body if isinstance(test.ops[0], (ast.Eq, ast.Is)) else node.orelse
        return None

    for node in tree.body:
        if not isinstance(node, ast.If):
            continue
        body = prod_branch(node)
        if not body or not any("DATABASES" in ast.dump(stmt) for stmt in body):
            continue
        namespace = dict(vars(module))
        namespace.pop("DATABASES", None)
        try:
            exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), namespace)
        except Exception as exc:
            return None, f"error al leer el bloque prod: {exc}"
        cfg = (namespace.get("DATABASES") or {}).get("default")
        if cfg:
            return dict(cfg), ""
    return None, f"el bloque `if prod:` de {path.name} no define DATABASES"


def db_config_from_url(url):
    """'postgresql://usuario:clave@host:5432/base' o una ruta a un archivo SQLite."""
    from urllib.parse import unquote, urlparse
    if re.match(r"^postgres(ql)?://", url, re.IGNORECASE):
        u = urlparse(url)
        return {"ENGINE": "django.db.backends.postgresql", "NAME": unquote(u.path.lstrip("/")),
                "USER": unquote(u.username or "postgres"), "PASSWORD": unquote(u.password or ""),
                "HOST": u.hostname or "localhost", "PORT": str(u.port or 5432)}
    path = re.sub(r"^sqlite3?:(//)?", "", url, flags=re.IGNORECASE)
    path = Path(path) if Path(path).is_absolute() else START_DIR / path
    return {"ENGINE": "django.db.backends.sqlite3", "NAME": str(path.resolve())}


def ask_postgres(base=None):
    """Pide los datos de conexión; `base` = valores sugeridos (ej. los del bloque prod)."""
    import getpass
    base = base or {}
    section("Datos de conexión a PostgreSQL")
    print(f"  {DIM}Enter = conservar el valor entre corchetes{RESET}")
    host = ask("Host", base.get("HOST") or "localhost")
    port = ask("Puerto", str(base.get("PORT") or 5432))
    name = ""
    while not name:
        name = ask("Base de datos", base.get("NAME"))
    user = ask("Usuario", base.get("USER") or "postgres")
    hint = " (Enter = la del settings)" if base.get("PASSWORD") else ""
    password = getpass.getpass(f"\n  {CYAN}›{RESET} Contraseña{hint}: ") or base.get("PASSWORD", "")
    return {**base, "ENGINE": "django.db.backends.postgresql", "NAME": name, "USER": user,
            "PASSWORD": password, "HOST": host, "PORT": port}


def describe_config(cfg):
    if "sqlite" in cfg.get("ENGINE", ""):
        return f"SQLite → {cfg.get('NAME')}"
    if "postgresql" in cfg.get("ENGINE", ""):
        unset = "(sin definir)"
        return (f"PostgreSQL → base '{cfg.get('NAME') or unset}' en {cfg.get('HOST') or unset}:"
                f"{cfg.get('PORT') or 5432} (usuario {cfg.get('USER') or unset})")
    return f"{cfg.get('ENGINE')} → {cfg.get('NAME')}"


def complete_prod_config(cfg):
    """Si al bloque prod le faltan datos (ej. variables de entorno sin definir), se piden."""
    missing = [k for k in ("NAME", "USER", "HOST") if not cfg.get(k)]
    if missing or not cfg.get("PASSWORD"):
        print(f"  {YELLOW}Al bloque prod le faltan datos ({', '.join(missing + ([] if cfg.get('PASSWORD') else ['PASSWORD']))}): complételos.{RESET}")
        return ask_postgres(cfg)
    return cfg


def choose_postgres(prod_cfg, prod_reason):
    section("PostgreSQL")
    if prod_cfg:
        option("1", "Usar los datos guardados en settings.py (bloque prod)",
               describe_config(prod_cfg), recommended=True)
    else:
        option("1", f"{DIM}Usar los datos guardados en settings.py (bloque prod){RESET}",
               f"No disponible: {prod_reason}")
    option("2", "Digitar los datos de conexión")
    op = ask_option({"1", "2"} if prod_cfg else {"2"}, "1" if prod_cfg else "2")
    if op == "1":
        return complete_prod_config(prod_cfg)
    return ask_postgres()


def choose_database(django_settings, args):
    """Base destino: --db <url|ruta|prod>, variable INSERCIONES_DB, o se pregunta.

    Se decide ANTES de django.setup() para que toda la conexión use la elegida.
    """
    default = django_settings.DATABASES["default"]
    prod_cfg, prod_reason = prod_database_config()
    if prod_cfg and "postgresql" not in prod_cfg.get("ENGINE", ""):
        prod_cfg, prod_reason = None, "el bloque prod no es PostgreSQL"
    value = None
    if "--db" in args:
        i = args.index("--db")
        if i + 1 >= len(args):
            sys.exit("Falta el valor de --db (ej. --db prod  o  --db postgresql://usuario@host:5432/base).")
        value = args.pop(i + 1)
        args.pop(i)
    value = value or os.environ.get("INSERCIONES_DB")
    if value and value.lower() == "prod":
        if not prod_cfg:
            sys.exit(f"--db prod: {prod_reason}.")
        cfg = complete_prod_config(prod_cfg)
    elif value:
        cfg = db_config_from_url(value)
        if "postgresql" in cfg["ENGINE"] and not cfg["PASSWORD"]:
            import getpass
            cfg["PASSWORD"] = getpass.getpass(f"  Contraseña de {cfg['USER']}@{cfg['HOST']}: ")
    elif "--si" in args:
        cfg = None  # modo no interactivo sin --db: la del proyecto
    else:
        section("1 · Base de datos DESTINO")
        option("1", "La configurada actualmente en el proyecto", describe_config(default))
        option("2", "PostgreSQL", "datos del bloque prod de settings.py o digitados", recommended=bool(prod_cfg))
        option("3", "Otro archivo SQLite")
        op = ask_option({"1", "2", "3"}, "2" if prod_cfg else "1")
        if op == "2":
            cfg = choose_postgres(prod_cfg, prod_reason)
        elif op == "3":
            cfg = db_config_from_url(ask("Ruta del archivo SQLite").strip('"'))
        else:
            cfg = None
    if cfg:
        # Se conservan las opciones generales (zona horaria, etc.) de la configuración original.
        merged = {k: v for k, v in default.items() if k not in ("ENGINE", "NAME", "USER", "PASSWORD", "HOST", "PORT", "OPTIONS")}
        merged.update(cfg)
        merged.setdefault("OPTIONS", {})
        if "sqlite" in merged["ENGINE"]:
            merged.pop("ATOMIC_REQUESTS", None)
        django_settings.DATABASES["default"] = merged


START_DIR = Path.cwd()  # para resolver rutas relativas (backup, --db)
PROJECT_ROOT = find_project_root()
ARGS = sys.argv[1:]
clear_screen()
banner()
choose_database(load_settings(PROJECT_ROOT), ARGS)
import django  # noqa: E402
django.setup()

from django.apps import apps  # noqa: E402
from django.conf import settings  # noqa: E402
from django.core.exceptions import ValidationError  # noqa: E402
from django.core.management.color import no_style  # noqa: E402
from django.db import connection, models, transaction  # noqa: E402
from django.utils import timezone  # noqa: E402


# ══════════════════════════════════════════════════════════════════════════
# LECTURA DEL BACKUP
# ══════════════════════════════════════════════════════════════════════════
_COPY_RE = re.compile(r"^COPY\s+(?:\"?[\w]+\"?\.)?\"?(\w+)\"?\s+\((.*)\)\s+FROM\s+stdin;\s*$", re.IGNORECASE)
_ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v", "\\": "\\"}
_ESC_RE = re.compile(r"\\(x[0-9a-fA-F]{1,2}|[0-7]{1,3}|.)")
NULL_MARK = "\\N"


def _copy_unescape(value):
    """Valor de una fila COPY (formato texto de PostgreSQL) -> str | None."""
    if value == NULL_MARK:
        return None
    if "\\" not in value:
        return value

    def repl(m):
        code = m.group(1)
        if code[0] == "x" and len(code) > 1:
            return chr(int(code[1:], 16))
        if code[0] in "01234567":
            return chr(int(code, 8))
        return _ESCAPES.get(code, code)
    return _ESC_RE.sub(repl, value)


def parse_dump(path, wanted_tables):
    """{tabla: (columnas, [filas como listas de str|None])} solo de las tablas pedidas.

    Devuelve también {tabla: cantidad} de todas las tablas del backup (informativo).
    """
    for encoding in ("utf-8", "latin-1"):
        try:
            return _parse_dump(path, wanted_tables, encoding)
        except UnicodeDecodeError:
            continue
    raise RuntimeError("No se pudo leer el backup (ni UTF-8 ni Latin-1).")


def _parse_dump(path, wanted_tables, encoding):
    data, counts = {}, {}
    current, cols, rows, n = None, None, None, 0
    size = os.path.getsize(path)
    last = time.time()
    with open(path, "r", encoding=encoding, newline="\n") as fh:
        for line in fh:
            if current is None:
                m = _COPY_RE.match(line)
                if m:
                    current = m.group(1).lower()
                    cols = [c.strip().strip('"') for c in m.group(2).split(",")]
                    rows = [] if current in wanted_tables else None
                    n = 0
                continue
            if line.startswith("\\.") and line.rstrip("\r\n") == "\\.":
                counts[current] = n
                if rows is not None:
                    data[current] = (cols, rows)
                current = None
                continue
            n += 1
            if rows is not None:
                # rstrip("\r\n"): tolera backups guardados con saltos de Windows (CRLF).
                # Es seguro porque COPY escribe los \r reales de los datos como "\r" escapado.
                values = line.rstrip("\r\n").split("\t")
                if len(values) == len(cols):
                    rows.append([_copy_unescape(v) for v in values])
            if time.time() - last > 2:
                last = time.time()
                print(f"\r   Leyendo backup... {fh.buffer.tell() * 100 // size if hasattr(fh, 'buffer') else ''}%", end="")
    print("\r" + " " * 40 + "\r", end="")
    if not counts:
        raise RuntimeError("El archivo no tiene bloques COPY: debe ser un pg_dump en formato texto (sin --inserts).")
    return data, counts


# ══════════════════════════════════════════════════════════════════════════
# MODELOS
# ══════════════════════════════════════════════════════════════════════════
def own_app_models():
    """Modelos de las apps propias: las que viven dentro de la carpeta del proyecto."""
    names = []
    for config in apps.get_app_configs():
        if config.label in APPS_DE_DJANGO:
            continue
        path = Path(config.path).resolve()
        if "site-packages" in path.parts:
            continue  # app de terceros, aunque el .venv esté dentro del proyecto
        try:
            path.relative_to(PROJECT_ROOT)
        except ValueError:
            continue  # app instalada fuera del proyecto
        names += [m._meta.label for m in config.get_models()]
    return names


def resolve_models():
    """Modelos a cargar, ordenados para que cada FK se cargue antes que quien la usa."""
    names = MODELOS if MODELOS is not None else getattr(settings, "INSERCIONES_MODELOS", None) or own_app_models()
    selected, unknown = [], []
    excluded = {e.lower() for e in EXCLUIR}
    for name in list(names) + list(MODELOS_EXTRA):
        if name.lower() in excluded:
            continue
        try:
            model = apps.get_model(name)
        except (LookupError, ValueError):
            unknown.append(name)
            continue
        if model not in selected:
            selected.append(model)
    if INCLUIR_DEPENDENCIAS:
        pending = list(selected)
        while pending:
            model = pending.pop(0)
            related = [f.related_model for f in model._meta.local_concrete_fields if f.is_relation]
            related += [f.related_model for f in model._meta.local_many_to_many]
            for rel in related:
                if (rel not in selected and rel._meta.label.lower() not in excluded
                        and rel._meta.db_table not in MAPEO_POR_CAMPO
                        and rel._meta.app_label not in APPS_DE_DJANGO):
                    selected.append(rel)
                    pending.append(rel)
    tables = {m._meta.db_table for m in selected}
    # Tablas intermedias ManyToMany cuyos dos lados se cargan (o se emparejan por campo).
    for model in list(selected):
        for field in model._meta.local_many_to_many:
            through = field.remote_field.through
            if not through._meta.auto_created:
                continue
            targets = {f.related_model._meta.db_table for f in through._meta.local_concrete_fields if f.is_relation}
            if targets <= tables | set(MAPEO_POR_CAMPO) and through not in selected:
                selected.append(through)

    # Orden topológico estable (respeta el orden configurado cuando no hay dependencia).
    ordered, visiting = [], set()

    def visit(model):
        if model in ordered or model in visiting:
            return
        visiting.add(model)
        for f in model._meta.local_concrete_fields:
            if f.is_relation and f.related_model in selected and f.related_model is not model:
                visit(f.related_model)
        visiting.discard(model)
        ordered.append(model)
    for model in selected:
        visit(model)
    return ordered, unknown


def source_table(model):
    table = model._meta.db_table
    return TABLAS_ORIGEN.get(table, table)


# ══════════════════════════════════════════════════════════════════════════
# CONVERSIÓN DE VALORES
# ══════════════════════════════════════════════════════════════════════════
_TEXT_FIELDS = (models.CharField, models.TextField, models.FileField)


class Invalid(Exception):
    pass


def to_python(field, raw):
    """Texto del backup -> valor Python para el campo (None si está vacío)."""
    if raw is None or raw.strip().lower() in ("none", "null"):
        return None
    if raw == "" and not isinstance(field, _TEXT_FIELDS):
        return None
    if field.is_relation:
        field = field.target_field
    if isinstance(field, models.BooleanField):
        low = raw.strip().lower()
        if low in ("t", "true", "1", "y", "yes", "s", "si"):
            return True
        if low in ("f", "false", "0", "n", "no"):
            return False
        raise Invalid(f"booleano inválido {raw!r}")
    try:
        value = field.to_python(raw)
    except (ValidationError, ValueError, TypeError) as exc:
        msg = exc.messages[0] if isinstance(exc, ValidationError) else str(exc)
        raise Invalid(f"valor inválido {raw[:40]!r} ({msg})")
    if isinstance(value, dt.datetime):
        if settings.USE_TZ and timezone.is_naive(value):
            value = timezone.make_aware(value, timezone.get_default_timezone())
        elif not settings.USE_TZ and timezone.is_aware(value):
            value = timezone.make_naive(value, timezone.get_default_timezone())
    return value


def fallback_value(field, row_values):
    """Valor para una columna NOT NULL sin dato en el backup."""
    if field.has_default():
        return field.get_default()
    if isinstance(field, models.DateTimeField):
        for name in ("created", "date_joined", "modified"):
            if isinstance(row_values.get(name), dt.datetime):
                return row_values[name]
        return timezone.now() if settings.USE_TZ else dt.datetime.now()
    if isinstance(field, models.DateField):
        return dt.date.today()
    if isinstance(field, _TEXT_FIELDS):
        return ""
    if isinstance(field, models.BooleanField):
        return False
    if isinstance(field, (models.IntegerField, models.FloatField, models.DecimalField)):
        return 0
    return None


def norm_key(value):
    """Clave para emparejar por nombre (MAPEO_POR_CAMPO): sin espacios ni mayúsculas."""
    if isinstance(value, str):
        return value.strip().upper()
    return value


# ══════════════════════════════════════════════════════════════════════════
# PLAN: qué filas se insertan, cuáles se ajustan y cuáles se omiten
# ══════════════════════════════════════════════════════════════════════════
# Columnas cuyo valor se reescribe desde el backup en registros que YA estaban cargados
# ({"tabla": {"columna", ...}}). Se llena con --reparar y con las columnas corregidas.
REPAIR = defaultdict(set)


class Plan:
    def __init__(self):
        self.tables = []      # [(model, columnas, [filas preparadas], resumen)]
        self.updates = []     # [(model, columna, [(valor, pk), ...])] reparaciones
        self.report = []      # [(tabla, id, acción, columna, detalle)]

    def log(self, table, pk, action, column, detail):
        self.report.append((table, pk, action, column, detail))


def load_existing(model):
    """pk, campos únicos, {columna: {valor: pk}} y combinaciones únicas que ya existen en la base."""
    pk = model._meta.pk
    uniques = [f for f in model._meta.local_concrete_fields if f.unique and not f.primary_key]
    together = [tuple(model._meta.get_field(n).column for n in group) for group in model._meta.unique_together]
    for c in model._meta.constraints:
        if isinstance(c, models.UniqueConstraint) and c.fields and c.condition is None:
            together.append(tuple(model._meta.get_field(n).column for n in c.fields))
    cols = [pk.column] + [f.column for f in uniques] + sorted({c for g in together for c in g})
    cols = list(dict.fromkeys(cols))
    with connection.cursor() as cur:
        cur.execute("SELECT {} FROM {}".format(", ".join(map(connection.ops.quote_name, cols)),
                                               connection.ops.quote_name(model._meta.db_table)))
        rows = cur.fetchall()
    idx = {c: i for i, c in enumerate(cols)}
    pks = {r[0] for r in rows}
    unique_vals = {f.column: {f.to_python(r[idx[f.column]]): r[0] for r in rows if r[idx[f.column]] is not None}
                   for f in uniques}
    together_vals = {g: {tuple(r[idx[c]] for c in g) for r in rows} for g in together}
    return pks, uniques, unique_vals, together_vals


def build_group_maps(dump):
    """{tabla: {id_backup: id_actual}} para las tablas de MAPEO_POR_CAMPO."""
    maps = {}
    for table, field in MAPEO_POR_CAMPO.items():
        if table not in dump:
            continue
        cols, rows = dump[table]
        if field not in cols or "id" not in cols:
            continue
        with connection.cursor() as cur:
            cur.execute("SELECT id, {} FROM {}".format(connection.ops.quote_name(field), connection.ops.quote_name(table)))
            current = {norm_key(v): pk for pk, v in cur.fetchall()}
        i_id, i_f = cols.index("id"), cols.index(field)
        maps[table] = {int(r[i_id]): current.get(norm_key(r[i_f])) for r in rows}
    return maps


def plan_model(model, dump, plan, known_ids, id_maps, merged):
    """Prepara las filas de un modelo. `merged` = {tabla: {id_omitido: id_que_quedó}}:
    filas omitidas por repetir un valor único (ej. la misma placa); las FK que las
    usaban se redirigen a la fila que sí quedó."""
    table = model._meta.db_table
    src = source_table(model)
    summary = {"tabla": table, "origen": src, "backup": 0, "insertar": 0, "existentes": 0,
               "omitidas": 0, "ajustes": 0, "conflictos": 0, "reparar": 0, "nota": ""}
    if src not in dump:
        summary["nota"] = "no está en el backup"
        return summary
    dump_cols, dump_rows = dump[src]
    summary["backup"] = len(dump_rows)
    renames = COLUMNAS_RENOMBRADAS.get(table, {})
    fields = model._meta.local_concrete_fields
    pk_field = model._meta.pk
    src_index = {c: i for i, c in enumerate(dump_cols)}
    missing = [f.column for f in fields if renames.get(f.column, f.column) not in src_index]
    ignored = [c for c in dump_cols if c not in {renames.get(f.column, f.column) for f in fields}]
    notes = []
    if missing:
        notes.append("sin dato en backup: " + ", ".join(missing))
    if ignored:
        notes.append("columnas del backup no usadas: " + ", ".join(ignored))
    summary["nota"] = " | ".join(notes)

    pks, uniques, unique_vals, together_vals = load_existing(model)
    known_ids[table] = set(pks)
    # Para FK a la misma tabla (ej. categoría padre): ids que vienen en el backup.
    if pk_field.column in src_index:
        incoming_ids = set()
        for r in dump_rows:
            try:
                incoming_ids.add(to_python(pk_field, r[src_index[pk_field.column]]))
            except Invalid:
                pass
    else:
        incoming_ids = set()

    # Identidad: IDENTITY_FIELD dice si un registro del backup ya está en la base,
    # aunque tenga otro id, y si un id ya lo usa OTRO registro (base con datos previos).
    uid_field = next((f for f in fields if f.name == IDENTITY_FIELD and f.unique), None)
    uid_map = unique_vals.get(uid_field.column, {}) if uid_field else {}
    is_through = model._meta.auto_created
    next_free = [max([p for p in known_ids[table] | incoming_ids if isinstance(p, int)], default=0) + 1]

    # Reparación: valores actuales en la base de las columnas a reescribir.
    #  - columnas pedidas (--reparar o corregidas): se reescriben con el valor del backup.
    #  - FK hacia registros que cambiaron de id (otro registro ocupaba su id, o estaban
    #    repetidos): si una carga anterior las dejó con el id crudo del backup, se corrigen.
    fk_redirect = [f for f in fields if f.is_relation and merged.get(f.related_model._meta.db_table)
                   and f.related_model._meta.db_table != table]
    repair_fields = [f for f in fields if f.column in REPAIR.get(table, ()) and not f.is_relation] + fk_redirect
    db_current = {}
    if repair_fields:
        q = connection.ops.quote_name
        with connection.cursor() as cur:
            cur.execute("SELECT {}, {} FROM {}".format(q(pk_field.column), ", ".join(q(f.column) for f in repair_fields), q(table)))
            db_current = {r[0]: r[1:] for r in cur.fetchall()}
    repairs = defaultdict(list)

    prepared = []
    for raw_row in dump_rows:
        values, adjust_log, skip = {}, [], None
        for f in fields:
            raw = raw_row[src_index[renames.get(f.column, f.column)]] if renames.get(f.column, f.column) in src_index else None
            try:
                value = to_python(f, raw)
            except Invalid as exc:
                value = None
                adjust_log.append((f.column, str(exc)))
            values[f.column] = value

        pk = values.get(pk_field.column)
        if is_through:
            # Tablas ManyToMany: el id no importa; se insertan sin id y se evita
            # repetir la combinación (unique_together).
            values[pk_field.column] = pk = None
        elif uid_field and values.get(uid_field.column) in uid_map:
            # El registro YA está en la base (mismo unique_id).
            db_pk = uid_map[values[uid_field.column]]
            if pk is not None and db_pk != pk:
                merged.setdefault(table, {})[pk] = db_pk  # sus FK apuntan al id de la base
            summary["existentes"] += 1
            for i, f in enumerate(repair_fields):
                new = values[f.column]
                current = db_current.get(db_pk, (None,) * len(repair_fields))[i]
                if f.is_relation:
                    redirected = merged[f.related_model._meta.db_table].get(new)
                    if redirected is None or redirected == new or current != new:
                        continue  # no cambió de id, o la base ya tiene otro valor (no se toca)
                    new = redirected
                max_len = getattr(f, "max_length", None)
                if isinstance(new, str) and max_len and isinstance(f, models.CharField):
                    new = new[:max_len]
                if new != current and not (new is None and current in ("", None)):
                    repairs[f.column].append((f.get_db_prep_save(new, connection), db_pk))
                    plan.log(table, db_pk, "REPARADA", f.column, f"{_short(current)} -> {_short(new)}")
            continue
        elif pk is not None and pk in known_ids[table]:
            if uid_field:
                # El id lo usa OTRO registro: se inserta con un id nuevo.
                new_pk = next_free[0]
                next_free[0] += 1
                merged.setdefault(table, {})[pk] = new_pk
                plan.log(table, pk, "CONFLICTO", pk_field.column,
                         f"el id {pk} ya lo usa otro registro en la base -> se inserta con id {new_pk}")
                summary["conflictos"] += 1
                values[pk_field.column] = pk = new_pk
            else:
                summary["existentes"] += 1
                continue

        for f in fields:
            col = f.column
            value = values[col]
            # FK: debe existir el registro relacionado.
            if f.is_relation and value is not None:
                rel_table = f.related_model._meta.db_table
                if rel_table in id_maps:
                    mapped = id_maps[rel_table].get(value)
                    if mapped is None:
                        adjust_log.append((col, f"{rel_table} {value} no existe en la base nueva"))
                    value = mapped
                elif rel_table == table:
                    value = merged.get(table, {}).get(value, value)
                    if value not in incoming_ids and value not in known_ids[table]:
                        adjust_log.append((col, f"{rel_table} {value} no existe"))
                        value = None
                else:
                    if rel_table not in known_ids:
                        known_ids[rel_table] = load_existing(f.related_model)[0]
                    if value in merged.get(rel_table, {}):
                        value = merged[rel_table][value]
                    if value not in known_ids[rel_table]:
                        adjust_log.append((col, f"{rel_table} {value} no existe"))
                        value = None
            # Texto vacío en campo único y nulo: NULL (si no, todos los vacíos chocan).
            if f.unique and f.null and isinstance(value, str) and not value.strip():
                value = None
            # Textos más largos que la columna (PostgreSQL no los acepta).
            max_len = getattr(f, "max_length", None)
            if isinstance(value, str) and max_len and len(value) > max_len and isinstance(f, models.CharField):
                adjust_log.append((col, f"texto recortado a {max_len} caracteres"))
                value = value[:max_len]
            if value is None and not f.null and not f.primary_key:
                if f.is_relation:
                    reason = next((d for c, d in adjust_log if c == col), "sin valor")
                    skip = f"{col} es obligatorio: {reason}"
                    break
                value = fallback_value(f, values)
                if col not in missing:
                    adjust_log.append((col, f"vacío -> valor por defecto {value!r}"[:120]))
            values[col] = value
        if skip:
            plan.log(table, pk, "OMITIDA", "", skip)
            summary["omitidas"] += 1
            continue

        # Campos únicos.
        for f in uniques:
            value = values[f.column]
            if value is None or value not in unique_vals[f.column]:
                continue
            owner = unique_vals[f.column][value]
            if f.null:
                adjust_log.append((f.column, f"{value!r} repetido (ya lo tiene id {owner}) -> NULL"))
                values[f.column] = None
            else:
                skip = f"{f.column}={value!r} repetido: se fusiona con id {owner}"
                if pk is not None:
                    merged.setdefault(table, {})[pk] = owner
                break
        if not skip:
            for group, seen in together_vals.items():
                combo = tuple(values[c] for c in group)
                if None not in combo and combo in seen:
                    skip = f"combinación repetida {dict(zip(group, combo))}"
                    break
            if skip and is_through:
                summary["existentes"] += 1  # el vínculo ya existe
                continue
        if skip:
            plan.log(table, pk, "OMITIDA", "", skip)
            summary["omitidas"] += 1
            continue

        for f in uniques:
            if values[f.column] is not None:
                unique_vals[f.column][values[f.column]] = pk
        for group, seen in together_vals.items():
            seen.add(tuple(values[c] for c in group))
        if pk is not None:
            known_ids[table].add(pk)
        for col, detail in adjust_log:
            plan.log(table, pk, "AJUSTADA", col, detail)
        summary["ajustes"] += bool(adjust_log)
        prepared.append(values)

    columns = [f.column for f in fields if not (f.primary_key and all(v.get(f.column) is None for v in prepared))]
    rows = [[f.get_db_prep_save(v[f.column], connection) for f in fields if f.column in columns] for v in prepared]
    summary["insertar"] = len(rows)
    plan.tables.append((model, columns, rows, summary))
    for column, pairs in repairs.items():
        plan.updates.append((model, column, pairs))
        summary["reparar"] += len(pairs)
    return summary


def build_plan(model_list, dump):
    plan = Plan()
    known_ids, merged = {}, {}
    id_maps = build_group_maps(dump)
    summaries = []
    for model in model_list:
        summaries.append(plan_model(model, dump, plan, known_ids, id_maps, merged))
    return plan, summaries


# ══════════════════════════════════════════════════════════════════════════
# SALIDAS: resumen, reporte, .sql y carga
# ══════════════════════════════════════════════════════════════════════════
def print_summary(summaries):
    head = (f"{'#':<3} {'Tabla':<38} {'Backup':>7} {'Insertar':>8} {'Ya están':>9} {'Id nuevo':>9}"
            f" {'Reparar':>8} {'Ajust.':>7} {'Omit.':>6}")
    print(head)
    print("-" * len(head))
    for i, s in enumerate(summaries, 1):
        omit = f"{RED}{s['omitidas']:>6}{RESET}" if s["omitidas"] else f"{0:>6}"
        conf = f"{YELLOW}{s['conflictos']:>9}{RESET}" if s["conflictos"] else f"{0:>9}"
        rep = f"{CYAN}{s['reparar']:>8}{RESET}" if s["reparar"] else f"{0:>8}"
        print(f"{i:<3} {s['tabla']:<38} {s['backup']:>7} {s['insertar']:>8} {s['existentes']:>9} {conf}"
              f" {rep} {s['ajustes']:>7} {omit}")
        if s["nota"]:
            print(f"    {DIM}{s['nota']}{RESET}")
    print("-" * len(head))
    print(f"    Insertar: {sum(s['insertar'] for s in summaries)}"
          f" | Ya están en la base: {sum(s['existentes'] for s in summaries)}"
          f" | Id nuevo (id ocupado por otro registro): {sum(s['conflictos'] for s in summaries)}"
          f" | Reparar: {sum(s['reparar'] for s in summaries)}"
          f" | Omitidas: {sum(s['omitidas'] for s in summaries)}")


def write_report(plan, out_dir):
    path = out_dir / "reporte.csv"
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(["tabla", "id", "accion", "columna", "detalle"])
        w.writerows(plan.report)
    return path


def sql_literal(value):
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return "'" + value.isoformat(" " if isinstance(value, dt.datetime) else "T") + "'"
    return "'" + str(value).replace("'", "''") + "'"


def write_sql(plan, out_dir):
    q = connection.ops.quote_name
    for i, (model, columns, rows, _) in enumerate(plan.tables, 1):
        path = out_dir / f"{i:02d}_{model._meta.db_table}.sql"
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(f"-- {len(rows)} filas para {connection.vendor} ({model._meta.label})\n")
            head = f"INSERT INTO {q(model._meta.db_table)} ({', '.join(map(q, columns))}) VALUES "
            for r in rows:
                fh.write(head + "(" + ", ".join(sql_literal(v) for v in r) + ");\n")
        print(f"   {path.name}: {len(rows)} filas")


_COLUMN_TYPES = {}


def _db_column_types(table):
    """{columna: tipo SQL real} de la base destino (ej. 'double precision', 'character varying(50)')."""
    if table not in _COLUMN_TYPES:
        types = {}
        with connection.cursor() as cur:
            if connection.vendor == "postgresql":
                cur.execute("SELECT a.attname, format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
                            "WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped", [table])
                types = dict(cur.fetchall())
            else:
                for col in connection.introspection.get_table_description(cur, table):
                    types[col.name] = str(col.type_code)
        _COLUMN_TYPES[table] = types
    return _COLUMN_TYPES[table]


def _short(value):
    text = repr(value)
    return text if len(text) <= 60 else text[:57] + "..."


def diagnose_error(table, columns, row, exc):
    """(columna, detalle) de un error al insertar: qué columna y qué valor lo causaron."""
    cause = exc.__cause__ or exc
    message = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
    values = dict(zip(columns, row)) if row is not None else {}
    found = []

    diag = getattr(cause, "diag", None)
    if diag is not None and getattr(diag, "column_name", None):
        found = [diag.column_name]
    elif diag is not None and getattr(diag, "constraint_name", None):
        try:
            with connection.cursor() as cur:
                found = connection.introspection.get_constraints(cur, table).get(diag.constraint_name, {}).get("columns") or []
        except Exception:
            found = []
    if not found:
        # Mensajes que nombran la columna: 'column "x"' (PostgreSQL) o 'failed: tabla.x' (SQLite).
        m = re.search(r'column "(\w+)"', message) or re.search(r"failed: \w+\.(\w+)", message)
        if m:
            found = [m.group(1)]
    if not found and values and connection.vendor == "postgresql":
        # Error de tipo/longitud sin columna en el mensaje: se prueba cada valor
        # contra el tipo real de su columna en la base.
        types = _db_column_types(table)
        for col, value in values.items():
            col_type = types.get(col)
            if value is None or not col_type:
                continue
            m = re.match(r"character varying\((\d+)\)|character\((\d+)\)", col_type)
            if m and isinstance(value, str) and len(value) > int(m.group(1) or m.group(2)):
                found = [col]
                break
            try:
                with transaction.atomic(), connection.cursor() as cur:
                    cur.execute(f"SELECT CAST(%s AS {col_type})", [value])
            except Exception:
                found = [col]
                break

    if not found:
        return "", message
    column = ", ".join(found)
    detail = message
    if len(found) == 1 and found[0] in values:
        col_type = _db_column_types(table).get(found[0]) if connection.vendor == "postgresql" else None
        detail += f" | valor: {_short(values[found[0]])}" + (f" | tipo en la base: {col_type}" if col_type else "")
    return column, detail


def apply_plan(plan, out_dir):
    """Inserta cada tabla en una transacción, con INSERT de varias filas por sentencia
    (rápido también contra un PostgreSQL remoto). Si una sentencia falla se reintenta
    fila por fila y se registran solo las filas que fallan."""
    q = connection.ops.quote_name
    total_ok, failed = 0, []
    max_params = connection.features.max_query_params or 30000
    for model, columns, rows, _ in plan.tables:
        table = model._meta.db_table
        if not rows:
            continue
        head = f"INSERT INTO {q(table)} ({', '.join(map(q, columns))}) VALUES "
        one_row = "(" + ", ".join(["%s"] * len(columns)) + ")"
        per_stmt = max(1, min(BATCH_SIZE, max_params // len(columns)))
        pk_pos = columns.index(model._meta.pk.column) if model._meta.pk.column in columns else None
        ok, table_failed = 0, []
        try:
            # Una transacción por tabla: las FK se validan al final (PostgreSQL las difiere),
            # así una fila puede apuntar a otra de la misma tabla que viene después.
            with transaction.atomic():
                for start in range(0, len(rows), per_stmt):
                    batch = rows[start:start + per_stmt]
                    try:
                        with transaction.atomic(), connection.cursor() as cur:
                            cur.execute(head + ", ".join([one_row] * len(batch)), [v for r in batch for v in r])
                        ok += len(batch)
                    except Exception:
                        for r in batch:
                            try:
                                with transaction.atomic(), connection.cursor() as cur:
                                    cur.execute(head + one_row, r)
                                ok += 1
                            except Exception as exc:
                                pk = r[pk_pos] if pk_pos is not None else ""
                                column, detail = diagnose_error(table, columns, r, exc)
                                table_failed.append((table, pk, "ERROR", column, detail))
                    if start % (per_stmt * 20) == 0:
                        print(f"\r   {table}: {ok}/{len(rows)}", end="")
        except Exception as exc:
            ok = 0
            column, detail = diagnose_error(table, columns, None, exc)
            table_failed = [(table, "", "ERROR", column, f"no se cargó la tabla: {detail}")]
        failed += table_failed
        mark = f"{GREEN}✔{RESET}" if ok == len(rows) else f"{RED}✖{RESET}"
        print(f"\r   {mark} {table}: {ok}/{len(rows)} insertadas" + " " * 10)
        total_ok += ok

    # Reparaciones: reescribe columnas de registros que ya estaban cargados.
    q = connection.ops.quote_name
    for model, column, pairs in plan.updates:
        table, pk_col = model._meta.db_table, model._meta.pk.column
        db_type = model._meta.get_field(next(f.name for f in model._meta.local_concrete_fields if f.column == column)).db_type(connection)
        done = 0
        try:
            with transaction.atomic():
                for start in range(0, len(pairs), 500):
                    batch = pairs[start:start + 500]
                    with connection.cursor() as cur:
                        if connection.vendor == "postgresql":
                            # Un solo UPDATE por lote (rápido contra un servidor remoto).
                            cur.execute(
                                f"UPDATE {q(table)} AS t SET {q(column)} = CAST(v.val AS {db_type}) "
                                f"FROM (VALUES {', '.join(['(%s, %s)'] * len(batch))}) AS v(val, id) "
                                f"WHERE t.{q(pk_col)} = v.id",
                                [x for pair in batch for x in pair])
                        else:
                            cur.executemany(f"UPDATE {q(table)} SET {q(column)} = %s WHERE {q(pk_col)} = %s", batch)
                    done += len(batch)
            print(f"   {GREEN}✔{RESET} {table}.{column}: {done} registro(s) reparados")
        except Exception as exc:
            failed.append((table, "", "ERROR", column, f"no se pudo reparar: {str(exc).strip().splitlines()[0]}"))
            print(f"   {RED}✖{RESET} {table}.{column}: no se pudo reparar ({str(exc).strip().splitlines()[0]})")

    # Secuencias de ids (PostgreSQL): que el próximo registro siga después del último cargado.
    statements = connection.ops.sequence_reset_sql(no_style(), [m for m, *_ in plan.tables])
    if statements:
        with transaction.atomic(), connection.cursor() as cur:
            for stmt in statements:
                cur.execute(stmt)

    if failed:
        plan.report.extend(failed)
        print(f"\n{RED}❌ {len(failed)} fila(s) con error (detalle de cada una en el reporte).{RESET}")
        # Resumen: errores agrupados por tabla y columna, con un valor de ejemplo.
        groups = defaultdict(list)
        for table, pk, _, column, detail in failed:
            # El tipo de error sin el valor concreto (para agrupar "…precision: "X"" y "…: "Y"").
            error = re.sub(r':\s*".*$', "", detail.split(" | ")[0])
            groups[(table, column or "(sin identificar)", error)].append(detail)
        print(f"\n  {'Filas':>6}  {'Tabla.columna':<40} Error")
        print(f"  {'-' * 6}  {'-' * 40} {'-' * 30}")
        for (table, column, error), items in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            print(f"  {len(items):>6}  {table + '.' + column:<40} {error[:80]}")
            examples = list(dict.fromkeys(d.split(" | valor: ")[1].split(" | ")[0] for d in items if " | valor: " in d))
            if examples:
                more = f" (+{len(examples) - 4} valores distintos más)" if len(examples) > 4 else ""
                print(f"  {'':>6}  {'':<40} {DIM}valores: {', '.join(examples[:4])}{more}{RESET}")
            types = {d.split(" | tipo en la base: ")[1] for d in items if " | tipo en la base: " in d}
            if types:
                print(f"  {'':>6}  {'':<40} {DIM}tipo de la columna en la base: {', '.join(types)}{RESET}")
    print(f"\n{GREEN}✅ Total insertado: {total_ok}{RESET}")
    return not failed


# ══════════════════════════════════════════════════════════════════════════
# PROGRAMA
# ══════════════════════════════════════════════════════════════════════════
def ask_dump_path(arg):
    if arg:
        path = Path(arg.strip().strip('"'))
    else:
        candidates = sorted(PROJECT_ROOT.glob("*.sql"), key=lambda p: p.stat().st_mtime, reverse=True)
        suggestion = candidates[0] if candidates else None
        section("2 · Backup PostgreSQL")
        print(f"  {DIM}Ruta completa del archivo .sql (puede arrastrarlo a la consola){RESET}")
        text = ask("Archivo", suggestion.name if suggestion else None).strip('"')
        path = Path(text) if text else None
    if not path:
        sys.exit("No se indicó el backup.")
    if not path.is_absolute():
        path = next((p for p in (START_DIR / path, PROJECT_ROOT / path) if p.is_file()), START_DIR / path)
    if not path.is_file():
        sys.exit(f"No existe el archivo: {path}")
    return path


def describe_db():
    return describe_config(settings.DATABASES["default"])


_TYPE_FAMILIES = {
    "int": {"AutoField", "BigAutoField", "SmallAutoField", "IntegerField", "BigIntegerField", "SmallIntegerField",
            "PositiveIntegerField", "PositiveBigIntegerField", "PositiveSmallIntegerField"},
    "float": {"FloatField"},
    "decimal": {"DecimalField"},
    "text": {"CharField", "TextField", "SlugField", "EmailField", "URLField", "FileField", "ImageField",
             "FilePathField", "GenericIPAddressField", "IPAddressField"},
    "bool": {"BooleanField", "NullBooleanField"},
    "datetime": {"DateTimeField"},
    "date": {"DateField"},
    "time": {"TimeField"},
    "uuid": {"UUIDField"},
    "json": {"JSONField"},
    "duration": {"DurationField"},
    "binary": {"BinaryField"},
}
# Combinaciones (modelo, base) que son compatibles aunque la familia difiera
# (ej. en SQLite los UUID se guardan como char(32) y los JSON como text).
_COMPATIBLE = {("uuid", "text"), ("json", "text"), ("decimal", "float"), ("float", "decimal"),
               ("int", "decimal"), ("duration", "int"), ("int", "float")}


def _family(internal_type):
    return next((fam for fam, names in _TYPE_FAMILIES.items() if internal_type in names), internal_type)


def check_schema(model_list):
    """Compara el tipo de cada columna de la base destino con el campo del modelo.

    Si la base no fue creada con las migraciones de ESTE proyecto (otra versión,
    otra instalación...) las columnas pueden tener otro tipo o no existir, y la carga
    fallaría fila por fila. Devuelve [(tabla, columna, en_modelo, en_base)].
    """
    problems = []
    with connection.cursor() as cur:
        for model in model_list:
            table = model._meta.db_table
            try:
                description = connection.introspection.get_table_description(cur, table)
            except Exception as exc:
                problems.append((table, "", "tabla", f"no se pudo leer ({exc})"))
                continue
            db_types = {}
            for col in description:
                try:
                    db_types[col.name] = connection.introspection.get_field_type(col.type_code, col)
                except KeyError:
                    db_types[col.name] = str(col.type_code)
            for f in model._meta.local_concrete_fields:
                expected = (f.target_field if f.is_relation else f).get_internal_type()
                if f.column not in db_types:
                    problems.append((table, f.column, expected, "NO EXISTE"))
                    continue
                pair = (_family(expected), _family(db_types[f.column]))
                if pair[0] != pair[1] and pair not in _COMPATIBLE:
                    problems.append((table, f.column, expected, db_types[f.column]))
    return problems


def project_models():
    """Todos los modelos de las apps del proyecto cuya tabla existe en la base destino
    (incluye tablas históricas e intermedias: la aplicación también escribe en ellas)."""
    existing = set(connection.introspection.table_names())
    result = []
    for model in apps.get_models(include_auto_created=True):
        app_dir = PROJECT_ROOT / model._meta.app_config.name.split(".")[0]
        if app_dir.is_dir() and model._meta.managed and model._meta.db_table in existing:
            result.append(model)
    return result


def schema_fix_sql(problems):
    """SQL que deja las columnas de la base como dicen los modelos (solo PostgreSQL)."""
    by_table = {m._meta.db_table: m for m in apps.get_models(include_auto_created=True)}
    q = connection.ops.quote_name
    statements = []
    for table, column, _expected, actual in problems:
        model = by_table.get(table)
        field = next((f for f in model._meta.local_concrete_fields if f.column == column), None) if model else None
        if field is None:
            continue
        if actual == "NO EXISTE":
            with connection.schema_editor(collect_sql=True) as editor:
                editor.add_field(model, field)
            statements += [s if s.rstrip().endswith(";") else s + ";" for s in editor.collected_sql]
        else:
            db_type = field.db_type(connection)
            statements.append(f"ALTER TABLE {q(table)} ALTER COLUMN {q(column)} TYPE {db_type} USING {q(column)}::{db_type};")
            if field.null:
                statements.append(f"ALTER TABLE {q(table)} ALTER COLUMN {q(column)} DROP NOT NULL;")
    return statements


SCHEMA_OK = True  # False si la base no coincide con los modelos y no se corrigió


def check_database(model_list, flags, action):
    """Conexión, tablas y tipos de columna. Si la base está vacía ofrece ejecutar migrate;
    si sus columnas no coinciden con los modelos, ofrece corregirlas."""
    global SCHEMA_OK
    _check_tables(model_list, flags)
    problems = check_schema(project_models())
    if not problems:
        return
    section("La base destino NO coincide con los modelos del proyecto")
    print(f"  Estas columnas tienen otro tipo (o no existen) en la base:\n")
    print(f"  {'Tabla.columna':<52} {'En el proyecto':<17} {'En la base'}")
    print(f"  {'-' * 52} {'-' * 17} {'-' * 14}")
    for table, column, expected, actual in problems:
        print(f"  {table + '.' + column:<52} {expected:<17} {RED}{actual}{RESET}")
    print(f"\n  {YELLOW}La base fue creada con otra versión del proyecto (sus migraciones no traen estos cambios).{RESET}")

    if connection.vendor != "postgresql":
        print(f"  {DIM}SQLite no valida los tipos de columna: se continúa.{RESET}")
        return
    statements = schema_fix_sql(problems)
    fix_file = RUN_DIR / "corregir_columnas.sql"
    fix_file.write_text("-- Correcciones para que la base coincida con los modelos del proyecto\n"
                        "BEGIN;\n" + "\n".join(statements) + "\nCOMMIT;\n", encoding="utf-8")
    print(f"\n  SQL de corrección ({len(statements)} sentencia(s)): {fix_file}")
    for s in statements:
        print(f"    {DIM}{s}{RESET}")

    wants_fix = "--corregir-columnas" in flags
    if not wants_fix and "--si" not in flags:
        print(f"\n  {YELLOW}Haga un backup de la base antes de corregirla.{RESET}")
        wants_fix = confirm("¿Aplicar estas correcciones en la base ahora?", False)
    if wants_fix:
        with transaction.atomic(), connection.cursor() as cur:
            for s in statements:
                cur.execute(s)
        _COLUMN_TYPES.clear()
        remaining = check_schema(project_models())
        if remaining:
            sys.exit(f"{RED}Después de corregir siguen diferentes: {remaining}{RESET}")
        print(f"  {GREEN}✔{RESET} Columnas corregidas.")
        # Lo que ya se había cargado en esas columnas pudo quedar alterado (ej. un BL
        # "015003" guardado como número 15003): se reescribe desde el backup.
        for table, column, _e, actual in problems:
            if actual != "NO EXISTE":
                REPAIR[table].add(column)
        return

    SCHEMA_OK = False
    if action == "simular" or action is None:
        print(f"  {YELLOW}Sin corregir: se puede revisar el resumen, pero no cargar.{RESET}")
        return
    if "--forzar" in flags:
        print(f"  {YELLOW}--forzar: se continúa; las filas que no encajen quedarán como ERROR en el reporte.{RESET}")
        SCHEMA_OK = True
        return
    sys.exit(f"  {RED}No se cargó nada.{RESET} Use --corregir-columnas, o --forzar para cargar de todos modos.")


def _check_tables(model_list, flags):
    from django.db.utils import OperationalError
    try:
        connection.ensure_connection()
    except OperationalError as exc:
        sys.exit(f"{RED}No se pudo conectar a la base destino:{RESET} {str(exc).strip()}")
    existing = set(connection.introspection.table_names())
    missing = [m._meta.db_table for m in model_list if m._meta.db_table not in existing]
    if not missing:
        return
    print(f"{YELLOW}La base destino no tiene {len(missing)} tabla(s) del proyecto "
          f"(ej. {', '.join(missing[:4])}).{RESET}")
    print("Hay que crearlas con las migraciones del proyecto (python manage.py migrate).")
    if "--migrar" in flags or ("--si" not in flags and confirm("¿Ejecutar migrate en esa base ahora?", False)):
        from django.core.management import call_command
        call_command("migrate", interactive=False, verbosity=1)
        # Las apps del proyecto crean datos base en ready() (ej. core: grupos/roles y
        # la máquina por defecto) solo si las tablas ya existían al arrancar. Se
        # repite ahora, como pasaría al iniciar la aplicación, para poder emparejar roles.
        for app_config in apps.get_app_configs():
            if (PROJECT_ROOT / app_config.name.split(".")[0]).is_dir():
                try:
                    app_config.ready()
                except Exception as exc:
                    print(f"{YELLOW}Aviso: {app_config.label}.ready() falló: {exc}{RESET}")
        existing = set(connection.introspection.table_names())
        missing = [t for t in missing if t not in existing]
        if not missing:
            return
        sys.exit(f"{RED}Después de migrate siguen faltando: {', '.join(missing)}{RESET}")
    sys.exit("No se cambió nada. (Use --migrar para crearlas automáticamente.)")


def confirm(text, auto):
    if auto:
        return True
    try:
        return input(f"\n  {YELLOW}?{RESET} {text} {DIM}(s/n){RESET}: ").strip().lower() == "s"
    except (EOFError, KeyboardInterrupt):
        sys.exit(f"\n\n  {YELLOW}Cancelado.{RESET}")


def run(action, plan, summaries, auto_yes):
    out_dir = RUN_DIR
    if action == "sql":
        section("Generando scripts SQL")
        write_sql(plan, out_dir)
    elif action == "aplicar":
        if not SCHEMA_OK:
            print(f"\n  {RED}No se puede cargar:{RESET} la base no coincide con los modelos (ver arriba). "
                  f"Corrija las columnas o use --forzar.")
            return
        n_ins = sum(s["insertar"] for s in summaries)
        n_rep = sum(s["reparar"] for s in summaries)
        what = f"{n_ins} filas" + (f" y reparar {n_rep}" if n_rep else "")
        if not confirm(f"¿Cargar {what} en {BOLD}{describe_db()}{RESET}?", auto_yes):
            print("  No se cambió nada.")
            return
        section("Cargando en la base de datos")
        apply_plan(plan, out_dir)
    report = write_report(plan, out_dir)
    print(f"\n  {DIM}Reporte de filas ajustadas/omitidas:{RESET} {report}")


def main():
    global RUN_DIR
    args = ARGS  # sin --db (ya se usó al elegir la base)
    if "--reparar" in args:
        # --reparar tabla.columna[,tabla.columna]: reescribe esas columnas desde el backup
        # en los registros que ya están en la base.
        i = args.index("--reparar")
        if i + 1 >= len(args):
            sys.exit("Falta el valor de --reparar (ej. --reparar inventario_producto.precio).")
        for item in args.pop(i + 1).split(","):
            table, _, column = item.strip().partition(".")
            if not column:
                sys.exit(f"--reparar: use tabla.columna (recibido: {item!r}).")
            REPAIR[table].add(column)
        args.pop(i)
    flags = {a for a in args if a.startswith("--")}
    positional = [a for a in args if not a.startswith("--")]
    RUN_DIR = PROJECT_ROOT / OUTPUT_DIR_NAME / dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    action = "aplicar" if "--aplicar" in flags else "sql" if "--sql" in flags else "simular" if "--simular" in flags else None

    dump_path = ask_dump_path(positional[0] if positional else None)

    section("Resumen de la operación")
    info("Proyecto", PROJECT_ROOT)
    info("Destino", f"{BOLD}{describe_db()}{RESET}")
    info("Backup", f"{dump_path} ({dump_path.stat().st_size / 1024 / 1024:.0f} MB)")

    model_list, unknown = resolve_models()
    if unknown:
        print(f"  {YELLOW}Modelos no encontrados en este proyecto (se ignoran): {', '.join(unknown)}{RESET}")
    check_database(model_list, flags, action)
    print(f"  {GREEN}✔{RESET} Conexión a la base destino correcta")
    wanted = {source_table(m) for m in model_list} | set(MAPEO_POR_CAMPO)
    print(f"  {DIM}Leyendo backup (puede tardar unos minutos)...{RESET}")
    dump, _counts = parse_dump(dump_path, wanted)
    print(f"  {DIM}Preparando datos...{RESET}")
    plan, summaries = build_plan(model_list, dump)
    section("3 · Qué se va a cargar")
    print_summary(summaries)

    if action:
        run(action, plan, summaries, "--si" in flags)
        return 0

    while True:
        section("4 · ¿Qué desea hacer?")
        option("1", "Cargar en la base de datos", describe_db(), recommended=True)
        option("2", "Generar scripts SQL (para revisar, sin cargar)")
        option("3", "Guardar solo el reporte de ajustes/omitidas")
        option("4", "Salir")
        op = ask_option({"1", "2", "3", "4"}, "1")
        if op == "1":
            run("aplicar", plan, summaries, False)
            return 0  # la base cambió: para otra carga, ejecutar de nuevo
        elif op == "2":
            run("sql", plan, summaries, False)
        elif op == "3":
            run("simular", plan, summaries, False)
        elif op == "4":
            return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        # Al aplicar, cada tabla va en su transacción: lo no confirmado se deshace.
        sys.exit(f"\n\n  {YELLOW}Interrumpido por el usuario.{RESET}")
