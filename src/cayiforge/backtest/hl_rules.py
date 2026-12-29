"""Las reglas oficiales de Hyperliquid para el perpetuo de BTC, con fecha: lee `hl_rules.toml`.

Una fila por cambio (docs/backtest.md, "Las reglas de Hyperliquid, con fecha"): desde cuándo rige
(`since`), dónde lo dice Hyperliquid (`source`), cuándo se comprobó por última vez (`measured`) y
los cinco valores (`VALUES`): comisiones del nivel 0, apalancamiento máximo, margen de
mantenimiento y lote. Un run se simula con la última en vigor el día en que se lanza
(`current`), aplicada a toda su historia; lo que cambió entre dos filas (`changes`), si una es
tan dura como otra (`compare`, Fam-1 = b) y cuáles entraron tras sellar una congelada (`entered`)
lo preguntan `freeze`, el juez, `incubate` y el panel; y si unas reglas son de alguna fila o
se escribieron a mano (`standing`).

Puro: solo la biblioteca estándar, sin el runner. Fuera del hash del simulador
(simulator.SIMULATOR), aunque `config.py` lo carga para dar a cada run su fila: lo que elige
queda escrito, valor a valor, en la config y en el resultado del run (`rules`), así que un
cambio aquí o en la tabla se ve por su valor, como uno en los datos del catálogo. Dentro,
añadir una fila pararía todas las incubaciones en marcha (Cayi, N-7 = a: se apunta y sigue).
"""

import datetime as dt
import math
import re
import tomllib
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path

TABLE = Path(__file__).with_name("hl_rules.toml")
# Lo que mueve la simulación: los campos de `config.Rules`.
VALUES = ("taker_fee", "maker_fee", "max_leverage", "maintenance_margin", "size_increment")
KEYS = ("since", "source", "measured", *VALUES)
# Lo que dice `compare` de unas reglas frente a otras.
SAME, HARDER, CHEAPER = "same", "harder", "cheaper"
# Lo que dice además `standing` de unas que no son de ninguna fila: un `[rules]` escrito a mano.
UNLISTED = "unlisted"
# Una comisión es una fracción del nocional: 0.045, el 0,045 % escrito como porcentaje, no cabe.
MIN_FEE, MAX_FEE = -0.001, 0.01
# Una dirección https con su host (algo.algo) y, si acaso, su ruta: "https://" sola no dice dónde.
SOURCE = re.compile(r"https://[^\s/.]+(\.[^\s/.]+)+(/\S*)?")


def today() -> dt.date:
    """Devuelve el día de hoy, en UTC: el que decide qué fila rige."""
    return dt.datetime.now(dt.UTC).date()


def rows(path: Path | None = None) -> list[dict]:
    """Lee la tabla y la valida entera; las fechas, como texto ISO, y los números, como float.

    :param path: la tabla; por defecto, `TABLE`.
    :returns: sus filas, en orden, cada una con las claves de `KEYS`, lista para JSON.
    :raises ValueError: si no se lee o no vale (`problems`), diciendo qué fila y qué campo.
    """
    path = path or TABLE
    try:
        raw = tomllib.loads(path.read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"{path} cannot be read ({type(exc).__name__}: {exc})") from exc
    if found := problems(raw):
        raise ValueError(f"{path}: {'; '.join(found)}")
    return [
        {
            "since": row["since"].isoformat(),
            "source": row["source"],
            "measured": row["measured"].isoformat(),
            **{k: float(row[k]) for k in VALUES[:-1]},
            "size_increment": row["size_increment"],
        }
        for row in raw["rules"]
    ]


def problems(raw: object) -> list[str]:
    """Dice qué le falta a una tabla recién leída (`tomllib.loads`) para valer; nada si vale.

    Solo `[[rules]]`, con al menos una fila; cada fila, con las claves de `KEYS` y ninguna más;
    `since` y `measured`, fechas, y `measured` entre `since` y hoy, con un día de margen (es el
    último día en que se comprobó que la fila regía: uno futuro, una errata de año, diría "today"
    para siempre al congelar); `source`, una dirección https con su host; las comisiones,
    fracciones entre `MIN_FEE` y `MAX_FEE` con taker >= maker; `max_leverage`, un entero >= 1;
    `maintenance_margin`, 1 / (2 × `max_leverage`), la regla de Hyperliquid; `size_increment`,
    una potencia de diez escrita sin exponente ni ceros de más. Y entre filas: `since`
    estrictamente creciente, y cada una distinta en algún valor de la anterior (si no, no es un
    cambio).
    """
    if not isinstance(raw, dict) or set(raw) != {"rules"}:
        return ["it must have [[rules]] rows and nothing else"]
    table = raw["rules"]
    if not isinstance(table, list) or not table or not all(isinstance(r, dict) for r in table):
        return ["[[rules]] must be a list of rows, with at least one"]
    found = [f"row {n}: {p}" for n, row in enumerate(table, 1) for p in row_problems(row)]
    if found:
        return found
    for n, (before, row) in enumerate(zip(table, table[1:], strict=False), 2):
        if row["since"] <= before["since"]:
            found.append(f"row {n}: since {row['since']} is not after the one of row {n - 1}")
        if not changes(before, row):
            found.append(f"row {n}: no value differs from row {n - 1}, so it is not a change")
    return found


def row_problems(row: dict) -> list[str]:
    """Dice qué le falta a una fila de la tabla para valer (`problems`); nada si vale."""
    missing = [k for k in KEYS if k not in row]
    unknown = [k for k in row if k not in KEYS]
    if missing or unknown:
        return [
            *([f"it lacks {', '.join(missing)}"] if missing else []),
            *([f"unknown {', '.join(unknown)}"] if unknown else []),
        ]
    found = [
        f"{k} = {row[k]!r} is not a date (YYYY-MM-DD, without quotes)"
        for k in ("since", "measured")
        if type(row[k]) is not dt.date
    ]
    if not found:
        since, measured = row["since"], row["measured"]
        if measured < since:
            found.append(
                f"measured = {measured} is before since = {since}: it is the last day the row "
                "was checked to be in force"
            )
        # Con el reloj de verdad, no con `today` (el día que elige la fila, que un test mueve), y un
        # día de margen: en España, la primera hora del día local es aún el anterior en UTC.
        if measured > (day := dt.datetime.now(dt.UTC).date() + dt.timedelta(days=1)):
            found.append(f"measured = {measured} is after today ({day}): a typo in the year?")
    source = row["source"]
    if not isinstance(source, str) or not SOURCE.fullmatch(source):
        found.append(f"source = {source!r} is not an https address")
    numbers = {k: row[k] for k in VALUES[:-1]}
    bad = [k for k, v in numbers.items() if not is_number(v)]
    found += [f"{k} = {row[k]!r} is not a number" for k in bad]
    if not bad:
        taker, maker, lev, maint = numbers.values()
        found += [
            f"{k} = {v!r} is not a fraction of the notional between {MIN_FEE} and {MAX_FEE} "
            "(0.00045 is 0.045%)"
            for k, v in (("taker_fee", taker), ("maker_fee", maker))
            if not MIN_FEE <= v <= MAX_FEE
        ]
        if taker < maker:
            found.append(f"taker_fee = {taker!r} is below maker_fee = {maker!r}")
        if lev != int(lev) or lev < 1:
            found.append(f"max_leverage = {lev!r} is not an integer from 1 up")
        elif not math.isclose(maint, 1 / (2 * lev), rel_tol=1e-12, abs_tol=0.0):
            found.append(
                f"maintenance_margin = {maint!r} is not 1 / (2 x max_leverage) = {1 / (2 * lev)!r}"
            )
    if not is_lot(row["size_increment"]):
        found.append(
            f"size_increment = {row['size_increment']!r} is not a power of ten in quotes, "
            'like "0.00001"'
        )
    return found


def is_number(value: object) -> bool:
    """Dice si `value` es un número finito (ni un `bool` ni un entero que no cabe en un float)."""
    if not isinstance(value, int | float) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # el entero enorme de una errata (revisor de la tanda B, m-5)
        return False


def is_lot(value: object) -> bool:
    """Dice si `value` es un lote: una potencia de diez hasta 1, escrita tal cual ("0.00001")."""
    if not isinstance(value, str):
        return False
    try:
        lot = Decimal(value)
    except InvalidOperation:
        return False
    sign, digits, exponent = lot.as_tuple()
    return (
        sign == 0
        and digits == (1,)
        and isinstance(exponent, int)
        and exponent <= 0
        and f"{lot:f}" == value
    )


def current(day: dt.date | None = None, table: Sequence[dict] | None = None) -> dict:
    """Devuelve la fila que rige el día `day`: la última con `since` hasta ese día.

    :param day: por defecto, hoy en UTC (`today`).
    :param table: las filas (`rows`), si ya se leyeron; si no, se leen.
    :raises ValueError: si la tabla no vale, o ninguna fila regía aún ese día.
    """
    day = day or today()
    table = rows() if table is None else table
    in_force = [row for row in table if row["since"] <= day.isoformat()]
    if not in_force:
        raise ValueError(f"no row of the Hyperliquid rules table was in force on {day}")
    return in_force[-1]


def values(row: dict) -> dict:
    """Devuelve de una fila solo los valores que mueven la simulación (`VALUES`)."""
    return {k: row[k] for k in VALUES}


def described(found: dict, day: dt.date | None = None, table: Sequence[dict] | None = None) -> dict:
    """Devuelve la fila entera de unos valores: la que apunta un run en su resultado (`rules`).

    La última de la tabla, de las que regían el día `day`, con esos mismos valores; si no son los
    de ninguna (un `[rules]` escrito a mano en la config), los valores con `since`, `source` y
    `measured` a None.

    :param found: los cinco valores (`VALUES`), como en `config.Rules`.
    :param day: por defecto, hoy en UTC.
    :param table: las filas (`rows`), si ya se leyeron; si no, se leen.
    """
    day = day or today()
    table = rows() if table is None else table
    for row in reversed(table):
        if row["since"] <= day.isoformat() and compare(found, row) == SAME:
            return dict(row)
    return {"since": None, "source": None, "measured": None, **values(found)}


def changes(old: dict, new: dict) -> list[dict]:
    """Dice qué valores cambian de unas reglas a otras, legible: `{"field", "from", "to"}`.

    Solo los de `VALUES`, en su orden; las fechas y la fuente no cuentan. Para la marca de la
    página de la incubación ("taker 0.045% -> 0.050%") y los mensajes de `freeze`.

    :param old: unas reglas: una fila entera o solo sus valores.
    :param new: las otras.
    """
    return [
        {"field": k, "from": old.get(k), "to": new.get(k)}
        for k in VALUES
        if differs(k, old.get(k), new.get(k))
    ]


def differs(field: str, a: object, b: object) -> bool:
    """Dice si un valor de las reglas es distinto en `a` y en `b`; el lote, como decimal."""
    if field == "size_increment":
        try:
            return Decimal(str(a)) != Decimal(str(b))
        except InvalidOperation:
            return True
    return a != b


def compare(rules: dict, than: dict) -> str:
    """Dice si unas reglas son las mismas que otras, más duras o más baratas.

    `SAME`: los cinco valores iguales. `HARDER`: ninguno más barato, es decir, comisiones y
    mantenimiento iguales o más altos, apalancamiento máximo igual o más bajo y el mismo lote.
    `CHEAPER`: todo lo demás, que es lo que obliga a repetir: algo más barato, un cambio mixto
    (sube el taker y baja el maker), otro lote (no tiene orden: redondea de otra forma) o unos
    valores que no se pueden comparar. Ante la duda, lo pesimista.

    :param rules: las reglas que se juzgan (las de una prueba): una fila o solo sus valores.
    :param than: con las que se comparan (las de hoy).
    """
    if not changes(rules, than):
        return SAME
    try:
        harder = (
            rules["taker_fee"] >= than["taker_fee"]
            and rules["maker_fee"] >= than["maker_fee"]
            and rules["maintenance_margin"] >= than["maintenance_margin"]
            and rules["max_leverage"] <= than["max_leverage"]
            and not differs("size_increment", rules["size_increment"], than["size_increment"])
        )
    except (KeyError, TypeError):
        return CHEAPER
    return HARDER if harder else CHEAPER


def standing(rules: dict, today: dict, table: Sequence[dict]) -> str:
    """Dice cómo cuentan en una familia unas reglas frente a las de hoy: `compare`, o `UNLISTED`.

    Fam-1 = b se decidió para los cambios oficiales de Hyperliquid: unas más duras que las
    de hoy fijan el listón si son de alguna fila de la tabla (las de antes de una bajada). Las
    que no son de ninguna (un `[rules]` escrito a mano, o unas que no constan enteras) salen
    `UNLISTED`, más duras o no, y se repiten como las más baratas: si no, una comisión inventada
    bajaría el listón de la familia (revisor de la tanda B, M-1; antes de la tabla eran otro
    supuesto, y `family_assumptions` las paraba, Au-9-c). Por sus valores frente a la tabla de
    hoy, no por la fila que apuntó el resultado.

    :param rules: las de una prueba: una fila o solo sus valores.
    :param today: la fila en vigor (`current`).
    :param table: las filas (`rows`).
    """
    said = compare(rules, today)
    if said == SAME or any(compare(rules, row) == SAME for row in table):
        return said
    return UNLISTED


def entered(
    sealed: dict,
    sealed_day: dt.date,
    day: dt.date | None = None,
    table: Sequence[dict] | None = None,
) -> list[dict]:
    """Lista las filas que entraron tras sellar unas reglas: el `rules_changed` de la incubación.

    Las que rigen el día `day` y van, en la tabla, detrás de la sellada: la última que ya regía
    el día del sello con esos mismos valores. Por su sitio en la tabla y no solo por su fecha:
    una fila añadida tarde, con un `since` anterior al sello (un cambio que nadie vio a tiempo),
    también sale. Si ninguna fila de entonces tiene esos valores, desde la que regía ese día.

    :param sealed: las reglas selladas en la congelada (sus valores).
    :param sealed_day: el día (UTC) en que se congeló.
    :param day: hasta qué día; por defecto, hoy en UTC.
    :param table: las filas (`rows`), si ya se leyeron; si no, se leen.
    :returns: esas filas, enteras y en orden; vacía si no entró ninguna.
    """
    day = day or today()
    table = rows() if table is None else table
    then = [n for n, row in enumerate(table) if row["since"] <= sealed_day.isoformat()]
    same = [n for n in then if compare(sealed, table[n]) == SAME]
    after = same[-1] + 1 if same else then[-1] if then else 0
    return [row for row in table[after:] if row["since"] <= day.isoformat()]
