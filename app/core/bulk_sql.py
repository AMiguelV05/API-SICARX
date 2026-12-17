"""INSERT de muchas filas con un texto SQL constante.

Por que importa: asyncpg prepara y guarda (por conexion) cada texto SQL distinto que recibe.
Un INSERT con .values(lista) - o el executemany con RETURNING, que SQLAlchemy reparte en lotes
de N VALUES - produce un texto distinto por cada numero de filas, y cada sentencia preparada
(miles de parametros) se queda en memoria. Medido: ~9 MB retenidos por conexion en 240
inserciones de 10-150 filas, contra ~0.3 MB con un texto constante (dic 2026, el worker crecia
~10 MB/dia por el sync de URREA).

- Sin RETURNING: `await db.execute(pg_insert(table)..., filas)` (executemany nativo de asyncpg,
  una sola sentencia de una fila).
- Con RETURNING: `unnest_insert` - un arreglo por columna, siempre el mismo SQL, sin el limite
  de 32767 parametros de asyncpg.
"""
from sqlalchemy import Table, bindparam, func, select
from sqlalchemy.dialects.postgresql import ARRAY, Insert, insert as pg_insert


def unnest_insert(table: Table, rows: list[dict]) -> Insert:
    """`INSERT INTO table (cols) SELECT unnest(:a), unnest(:b) ...` con las columnas de rows[0].
    Todas las filas deben traer las mismas claves. Encadena on_conflict_* / returning encima."""
    columns = list(rows[0])
    arrays = [
        bindparam(f"unnest_{c}", [row[c] for row in rows], type_=ARRAY(table.c[c].type))
        for c in columns
    ]
    return pg_insert(table).from_select(columns, select(*(func.unnest(a).label(c) for a, c in zip(arrays, columns))))
