"""Translate common profile searches into bounded, read-only queries."""

from dataclasses import dataclass
import json
import re
from uuid import UUID

from psycopg import IsolationLevel, sql

from local_db import split_table
from profile_table import TEXT_TYPES, get_columns
from quality_checks import trimmed


STATES = {
    "Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR", "California": "CA",
    "Colorado": "CO", "Connecticut": "CT", "Delaware": "DE", "Florida": "FL", "Georgia": "GA",
    "Hawaii": "HI", "Idaho": "ID", "Illinois": "IL", "Indiana": "IN", "Iowa": "IA", "Kansas": "KS",
    "Kentucky": "KY", "Louisiana": "LA", "Maine": "ME", "Maryland": "MD", "Massachusetts": "MA",
    "Michigan": "MI", "Minnesota": "MN", "Mississippi": "MS", "Missouri": "MO", "Montana": "MT",
    "Nebraska": "NE", "Nevada": "NV", "New Hampshire": "NH", "New Jersey": "NJ",
    "New Mexico": "NM", "New York": "NY", "North Carolina": "NC", "North Dakota": "ND",
    "Ohio": "OH", "Oklahoma": "OK", "Oregon": "OR", "Pennsylvania": "PA", "Rhode Island": "RI",
    "South Carolina": "SC", "South Dakota": "SD", "Tennessee": "TN", "Texas": "TX", "Utah": "UT",
    "Vermont": "VT", "Virginia": "VA", "Washington": "WA", "West Virginia": "WV",
    "Wisconsin": "WI", "Wyoming": "WY", "District of Columbia": "DC",
}
STATE_BY_TOKEN = {token.casefold(): name for name, code in STATES.items() for token in (name, code)}
STATE_NAMES = "|".join(map(re.escape, sorted(STATES, key=len, reverse=True)))
STATE_CODES = "|".join(STATES.values())
LOCATION = re.compile(
    rf"\b(?i:in|from|state(?:\s+is|\s*=)?)\s+"
    rf"(?:(?P<city>[\w .'-]+),\s*)?"
    rf"(?P<state>(?i:{STATE_NAMES})|{STATE_CODES})\b",
)
CITY_ONLY = re.compile(
    r"\b(?:in|from)\s+([a-z][a-z .'-]*?)(?=\s+(?:with|without|and|whose|who|that|have)\b|[.?!,]|$)",
    re.I,
)
LIMIT = 25
PROVIDER_TABLE = ("public", "New_provider")


@dataclass(frozen=True)
class ProfileSearch:
    state: str | None = None
    city: str | None = None
    has_resume: bool | None = None
    count_only: bool = False
    has_contact: bool = False
    credentials: tuple[str, ...] = ()
    credential_label: str | None = None
    group_by: str | None = None


def parse_profile_search(question, *, allow_missing_contact=False):
    if not re.search(r"\b(fetch|find|show|list|get|which|who|how many|count|check)\b", question, re.I):
        return None
    if not re.search(r"\b(profiles?|providers?|records?|people|rows)\b", question, re.I):
        return None
    cleaned = question.replace("é", "e").replace("É", "E")
    missing_contact = re.search(
        r"\b(?:without|missing|no|don't have|do not have)\s+"
        r"(?:(?:an?|either|any)\s+)*(?:emails?|phone|contact (?:details|info))\b",
        cleaned, re.I,
    )
    if missing_contact and not allow_missing_contact:
        raise ValueError("Provider search returns records with contact information. Use a quality check for missing contact details.")
    locations = list(LOCATION.finditer(cleaned))
    states = {STATE_BY_TOKEN[match["state"].casefold()] for match in locations}
    if len(states) > 1:
        raise ValueError("Search one state at a time.")
    state = next(iter(states), None)
    city = next((match["city"].strip() for match in locations if match["city"]), None)
    if not state and (location := CITY_ONLY.search(cleaned)):
        candidate = location[1].strip()
        if candidate.casefold() not in {"this table", "the table", "neon"}:
            city = candidate
    has_resume = None
    if re.search(r"\b(resumes?|resume_url|resume_sections)\b", cleaned, re.I):
        has_resume = not bool(re.search(
            r"\b(without|missing|no|don't have|do not have)\b[^.?!]{0,30}\bresumes?\b", cleaned, re.I
        ))
    count_only = bool(re.search(r"\b(how many|count)\b", question, re.I))
    has_contact = not missing_contact and bool(re.search(
        r"\b(?:with|have|has|having)\s+"
        r"(?:(?:an?|either|their|at least one(?: of)?)\s+)*"
        r"(?:email|phone|contact (?:details|info))\b",
        cleaned, re.I,
    ))
    if state or city or has_resume is not None or has_contact:
        return ProfileSearch(state, city, has_resume, count_only, has_contact)
    return None


def resume_expression(columns):
    options = []
    if columns.get("resume_url") in TEXT_TYPES:
        options.append(sql.SQL("COALESCE({} <> '', FALSE)").format(trimmed(sql.Identifier("t", "resume_url"))))
    if columns.get("resume_sections") in {"json", "jsonb"}:
        value = sql.Identifier("t", "resume_sections")
        options.append(sql.SQL("""
            COALESCE(jsonb_typeof({0}::jsonb) IN ('array', 'object')
                     AND {0}::jsonb NOT IN ('[]'::jsonb, '{{}}'::jsonb), FALSE)
        """).format(value))
    return sql.SQL("({})").format(sql.SQL(" OR ").join(options)) if options else None


def provider_state_values(cursor, table, state):
    # Step through distinct state values using the provider table's state index.
    cursor.execute(sql.SQL("""
        WITH RECURSIVE states(code) AS (
            (SELECT state_code FROM {0}
             WHERE state_code IS NOT NULL ORDER BY state_code LIMIT 1)
            UNION ALL
            SELECT next_.code FROM states AS previous
            CROSS JOIN LATERAL (
                SELECT state_code AS code FROM {0}
                WHERE state_code > previous.code ORDER BY state_code LIMIT 1
            ) AS next_
        )
        SELECT code FROM states WHERE upper({1}) IN (%s, %s)
    """).format(table, trimmed(sql.Identifier("code"))), (STATES[state], state.upper()))
    return [code for (code,) in cursor.fetchall()]


def search_filters(cursor, schema, name, columns, search, *, require_contact=False):
    filters, parameters = [], []
    if search.state:
        if columns.get("state_code") not in TEXT_TYPES:
            raise ValueError("State search requires a text state_code column.")
        if (schema, name) == PROVIDER_TABLE:
            codes = provider_state_values(cursor, sql.Identifier(schema, name), search.state)
            filters.append(sql.SQL('"t"."state_code" = ANY(%s)'))
            parameters.append(codes)
        else:
            filters.append(sql.SQL("upper({}) IN (%s, %s)").format(trimmed(sql.Identifier("t", "state_code"))))
            parameters.extend((STATES[search.state], search.state.upper()))
    if search.city:
        if columns.get("city") not in TEXT_TYPES:
            raise ValueError("City search requires a text city column.")
        filters.append(sql.SQL("lower({}) = lower(%s)").format(trimmed(sql.Identifier("t", "city"))))
        parameters.append(search.city)
    if search.credentials:
        if columns.get("credential") not in TEXT_TYPES:
            raise ValueError("Credential search requires a text credential column.")
        filters.append(sql.SQL("upper({}) = ANY(%s)").format(trimmed(sql.Identifier("t", "credential"))))
        parameters.append(list(search.credentials))
    if search.has_resume is not None:
        resume = resume_expression(columns)
        if resume is None:
            raise ValueError("Resume search requires resume_url or resume_sections.")
        filters.append(resume if search.has_resume else sql.SQL("NOT {}").format(resume))
    if require_contact or search.has_contact:
        filters.append(contact_expression([field for field in ("email", "phone")
                                           if columns.get(field) in TEXT_TYPES]))
    if not filters:
        raise ValueError("Specify a state, city, or resume filter.")
    return sql.SQL(" AND ").join(filters), tuple(parameters)


def contact_expression(fields):
    if not fields:
        raise ValueError("Contactable provider search requires a text email or phone column.")
    checks = [
        sql.SQL("COALESCE({} <> '', FALSE)").format(trimmed(sql.Identifier("t", field)))
        for field in fields
    ]
    return sql.SQL("({})").format(sql.SQL(" OR ").join(checks))


def describe_filters(search, *, require_contact=False):
    labels = []
    if search.state:
        labels.append(f"State = {search.state}")
    if search.city:
        labels.append(f"City = {search.city}")
    if search.credential_label:
        labels.append(f"Credential = {search.credential_label}")
    if search.has_resume is not None:
        labels.append("Has a stored resume" if search.has_resume else "Has no stored resume")
    if require_contact or search.has_contact:
        labels.append("Has an email or phone")
    return labels


def search_profiles(url, table_name, search, *, connect):
    schema, name = split_table(table_name)
    table = sql.Identifier(schema, name)
    require_contact = (schema, name) == PROVIDER_TABLE
    fast_page = require_contact and not search.count_only
    with connect(url) as connection:
        connection.read_only = True
        connection.isolation_level = IsolationLevel.REPEATABLE_READ
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = '25s'" if search.count_only or search.group_by
                           else "SET LOCAL statement_timeout = '5s'")
            metadata = get_columns(cursor, schema, name)
            columns = {column["name"]: column["postgres_type"] for column in metadata
                       if column["type_schema"] == "pg_catalog"}
            where, parameters = search_filters(cursor, schema, name, columns, search,
                                               require_contact=require_contact)
            if search.group_by:
                if search.group_by not in {"city", "credential"} or columns.get(search.group_by) not in TEXT_TYPES:
                    raise ValueError("Breakdowns support city or credential.")
                group = trimmed(sql.Identifier("t", search.group_by))
                cursor.execute(sql.SQL("""
                    SELECT {0} AS category, count(*) AS providers
                    FROM {1} AS t WHERE {2} AND {0} <> ''
                    GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 10
                """).format(group, table, where), parameters)
                rows = [{search.group_by: value, "providers": count} for value, count in cursor.fetchall()]
                return {"table": f"{schema}.{name}", "search": search, "total": None, "rows": rows,
                        "has_more": False, "contact_required": require_contact, "group_by": search.group_by}
            if search.count_only:
                cursor.execute(sql.SQL("SELECT count(*) FROM {} AS t WHERE {}").format(table, where), parameters)
                return {"table": f"{schema}.{name}", "search": search, "total": cursor.fetchone()[0],
                        "rows": [], "has_more": False, "contact_required": require_contact}
            fields = [field for field in (
                "provider_id", "profile_id", "first_name", "last_name", "credential",
                "city", "state_code", "email", "phone",
            )
                      if field in columns]
            projection = [sql.Identifier("t", field) for field in fields]
            resume = resume_expression(columns)
            if resume is not None:
                projection.append(sql.SQL("{} AS has_resume").format(resume))
                fields.append("has_resume")
            if not fast_page:
                projection.append(sql.SQL("count(*) OVER ()"))
            order = (sql.SQL('ORDER BY "t"."profile_id"::text')
                     if not fast_page and "profile_id" in columns else sql.SQL(""))
            cursor.execute(sql.SQL("SELECT {} FROM {} AS t WHERE {} {} LIMIT %s").format(
                sql.SQL(", ").join(projection), table, where, order
            ), (*parameters, LIMIT + 1 if fast_page else LIMIT))
            rows = cursor.fetchall()
    total = (None if len(rows) > LIMIT else len(rows)) if fast_page else (rows[0][-1] if rows else 0)
    results = [dict(zip(fields, row if fast_page else row[:-1], strict=True)) for row in rows[:LIMIT]]
    for item in results:
        for key in ("provider_id", "profile_id"):
            if key in item and item[key] is not None:
                item[key] = str(item[key])
    return {"table": f"{schema}.{name}", "search": search, "total": total, "rows": results,
            "has_more": total is None or total > len(results), "contact_required": require_contact}


def load_provider_details(url, provider_ids, *, connect):
    if not 1 <= len(provider_ids) <= LIMIT:
        raise ValueError(f"Full details are available for up to {LIMIT} returned providers.")
    ids = [UUID(str(provider_id)) for provider_id in provider_ids]
    query = sql.SQL("""
        SELECT t.* FROM {} AS t
        WHERE "t"."provider_id" = ANY(%s) AND {}
        ORDER BY array_position(%s, "t"."provider_id")
    """).format(sql.Identifier(*PROVIDER_TABLE), contact_expression(("email", "phone")))
    with connect(url) as connection:
        connection.read_only = True
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = '5s'")
            cursor.execute(query, (ids, ids))
            fields = [column.name for column in cursor.description]
            rows = cursor.fetchall()
    return [dict(zip(fields, (display_value(value) for value in row), strict=True)) for row in rows]


def display_value(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str)
    if isinstance(value, (UUID, bytes, memoryview)):
        return str(value) if isinstance(value, UUID) else bytes(value).hex()
    return value
