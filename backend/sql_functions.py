"""The SQL functions the guard lets a query call: an allowlist, the same for every dialect.

Names are the ones people and the LLM write, in Trino, Impala or DuckDB. sqlglot turns many
of them into its own expression types (date_format becomes TimeToStr, for example), so the
allowed types are found by parsing each name here, once per process. A function that is not
listed is refused, so a new warehouse function that reads files, environment variables,
settings or other systems never gets through by default. Table functions are refused
separately, by where they appear.
"""

from functools import cache

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

NAMES = """
sum avg mean count min max stddev stddev_pop stddev_samp std variance var_pop var_samp approx_distinct
approx_count_distinct approx_percentile approx_median appx_median approx_quantile percentile percentile_cont
percentile_disc percentile_approx median mode quantile quantile_cont quantile_disc count_if countif sum_if
arbitrary any_value first last first_value last_value bool_and bool_or every array_agg string_agg listagg
group_concat ndv corr covar_pop covar_samp regr_slope regr_intercept regr_r2 max_by min_by arg_max arg_min argmax
argmin geometric_mean geomean kurtosis skewness entropy histogram list

row_number rank dense_rank percent_rank cume_dist ntile lag lead nth_value

coalesce nullif ifnull nvl nvl2 if iif greatest least zeroifnull nullifzero isnull isnotnull isnan is_nan isinf
is_finite is_infinite try decode cast try_cast typeof

abs ceil ceiling floor round trunc truncate sign sqrt cbrt power pow exp ln log log2 log10 mod pmod fmod pi radians
degrees sin cos tan asin acos atan atan2 sinh cosh tanh div width_bucket random rand e bin hex unhex conv negative
positive factorial even

lower upper lcase ucase length char_length character_length len octet_length concat concat_ws substr substring
substring_index left right trim ltrim rtrim btrim lpad rpad replace reverse split split_part strpos position instr
locate starts_with ends_with like ilike regexp_like regexp_extract regexp_replace regexp_matches regexp_count
regexp_full_match regexp_split_to_array translate repeat initcap format printf chr ascii md5 sha1 sha256 to_hex
from_hex levenshtein contains strip_accents base64 to_base64 from_base64 string_split str_split prefix suffix

now current_date current_timestamp current_time localtime localtimestamp today getdate date_trunc datetrunc
date_part datepart extract year quarter month week weekofyear week_of_year isoyear day dayofmonth day_of_month
dayofweek day_of_week dow isodow dayofyear day_of_year doy hour minute second millisecond year_of_week yow
last_day_of_month last_day date_add date_sub adddate subdate datediff date_diff datesub dateadd months_between
months_add months_sub add_months years_add years_sub days_add days_sub weeks_add weeks_sub hours_add hours_sub
date_format format_datetime from_timestamp to_timestamp to_date to_char date_parse parse_datetime strftime strptime
try_strptime from_unixtime unix_timestamp to_unixtime from_iso8601_timestamp from_iso8601_date to_iso8601 date
timestamp make_date make_timestamp dayname monthname epoch epoch_ms age date_from_parts to_utc_timestamp
from_utc_timestamp next_day int_months_between

cardinality array_length element_at array_join array_contains list_contains size json_extract json_extract_scalar
get_json_object json_value
""".split()

# Forms that are not written as name(...) but still parse to function expressions.
_SYNTAX = (
    "CASE WHEN a THEN b ELSE c END", "CASE a WHEN 1 THEN b END", "CAST(a AS DOUBLE)", "TRY_CAST(a AS DOUBLE)",
    "EXTRACT(YEAR FROM a)", "a::INT", "COUNT(*)", "COUNT(DISTINCT a)", "CURRENT_DATE", "CURRENT_TIMESTAMP",
    "DATE '2024-01-01'", "TIMESTAMP '2024-01-01 00:00:00'", "a + INTERVAL '1' DAY", "a || b", "x[1]",
    "SUBSTRING(a FROM 1 FOR 2)", "POSITION('a' IN b)", "TRIM(BOTH ' ' FROM a)", "EXISTS (SELECT 1 FROM t)", "ARRAY[1, 2]",
    "a RLIKE 'x'", "a REGEXP 'x'", "COUNT(*) FILTER (WHERE a > 1)", "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY a)",
    "CURRENT_TIME", "GROUPING(a)",
)
_DIALECTS = ("trino", "hive", "duckdb")


@cache
def allowed() -> tuple[frozenset, frozenset]:
    """(sqlglot expression type names, lower-case names of functions sqlglot does not know)."""
    typed, anonymous = set(), set()
    samples = [f"{name}({args})" for name in NAMES for args in ("", "a", "a, b", "a, b, c")] + list(_SYNTAX)
    for dialect in _DIALECTS:
        for sample in samples:
            try:
                tree = sqlglot.parse_one(f"SELECT {sample} FROM t", read=dialect)
            except (SqlglotError, ValueError, TypeError):
                continue
            for node in tree.walk():
                if isinstance(node, exp.Anonymous):
                    anonymous.add(str(node.name).lower())
                elif isinstance(node, exp.Func):
                    typed.add(type(node).__name__)
    return frozenset(typed), frozenset(anonymous) & frozenset(NAMES)


def is_allowed(node: exp.Func) -> bool:
    typed, anonymous = allowed()
    if isinstance(node, exp.Anonymous):
        return str(node.name).lower() in anonymous
    return type(node).__name__ in typed


def name_of(node: exp.Func) -> str:
    if isinstance(node, exp.Anonymous):
        return str(node.name)
    try:
        return node.sql_name().lower()
    except Exception:
        return type(node).__name__.lower()
