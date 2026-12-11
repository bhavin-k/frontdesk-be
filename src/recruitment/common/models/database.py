from typing import Any

import psycopg

type Row = dict[str, Any]
type Connection = psycopg.Connection[Row]
